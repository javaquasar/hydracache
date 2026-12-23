"""Build the clean C1 test harness in an isolated offline copy of S2 §175c."""
from argparse import ArgumentParser
from hashlib import file_digest
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
BRANCH = ROOT / "target/od7-pipeline-075/section-182/c1"
BASE = ROOT / "target/od7-pipeline-075/section-175c"
SUPPORT = Path("crates/hydracache-server/tests/support")
SOURCE = BASE / "source-s2-175c/source.tar.gz"
SOURCE_SHA = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
PLACEMENT = BASE / "s2-175c-be/attempts/comparison-e-c1-1/archive/evidence.tar.gz"
PLACEMENT_SHA = "bb1414e33dff5b7bd2c73a5d39fdb3179e98a19210be6ca541b99baa48c58d90"
CASES = ("local182_plan","local182_legacy128","local182_refusals","local182_bundle")
PINNED_RUNTIME = ("imap_od7_planned.rs", "imap_od7_measurement.rs", "imap_od7_rtt.rs",
                  "imap_od7_ack_receipt.rs", "imap_od7_ax42_cpu.rs", "imap_od7_ax42_timer.rs")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def save(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")


def helper(rel, pin):
    path = HERE.parent / rel
    require(sha(path) == pin, rel)
    spec = importlib.util.spec_from_file_location(path.stem, path)
    lib = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lib)
    return lib


def assemble(tree, out):
    require(sha(SOURCE) == SOURCE_SHA and sha(PLACEMENT) == PLACEMENT_SHA, "sealed inputs")
    previous = helper("clean/order176b/install.py",
                      "f62c6f1ced9029ebb133ea025ead386e1cdcd4a6f44f026ac1797402a97297c9")
    fixture = helper("c4/fixture_install.py",
                     "fda860b496982e819e398fe14c59214c25eb1b4ed3f239e54663a41bb42c38fb")
    with tarfile.open(SOURCE) as inp:
        for name, info in previous.file_index(inp).items():
            dest = tree / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with inp.extractfile(info) as reader, dest.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            dest.chmod(info.mode & 0o777)
    def contents():
        return {p.relative_to(tree).as_posix(): sha(p) for p in tree.rglob("*") if p.is_file()}
    before = contents()
    require(len(before) == 1040, "source file count")
    overlay = fixture.FixtureOverlay(tree)
    fixture.owner_registration(overlay)
    overlay.edit("imap_od7_fixed_owners","struct Plan {\n","pub(super) struct Plan {\n")
    overlay.edit("imap_od7_fixed_owners","fn plan_contract(\n","pub(super) fn plan_contract(\n")
    overlay.edit("imap_od7_fixed_owners","invalid registered C4 payload_bytes","invalid registered payload_bytes")
    overlay.edit("imap_od7_fixed_owners","C4 payload_bytes changed across registered blocks",
                 "payload_bytes changed across registered blocks")
    overlay.edit("imap_od7_fixed_owners",'Path::new(env!("CARGO_BIN_EXE_hydracache-server"))',
                 "crate::c1_bundle::daemon()")

    def adapt(old, new):
        overlay.edit("imap_od7_ax42", old, new)

    anchor = '#[path = "imap_od7_ax42_cpu.rs"]'
    adapt(anchor, '#[path = "c1_clean.rs"]\nmod local_c1_182;\n\n' + anchor)
    adapt("    observation_sensors: Option<Sensors>,", "    observation_sensors: Option<Sensors>,\n"
          "    payload_bytes: Option<usize>,")
    adapt("        observation_sensors: None,", "        observation_sensors: None,\n        payload_bytes: None,")
    adapt("impl Config {", """impl Config {
    fn payload_bytes(&self) -> usize {
        self.payload_bytes.unwrap_or(PAYLOAD_BYTES)
    }
""")
    adapt("                        if let Some(sensors) = self.observation_sensors {",
          '''                        if let Some(size) = self.payload_bytes {
                            dispatch["payload_bytes"] = json!(size);
                        }
                        if let Some(sensors) = self.observation_sensors {''')
    adapt("    fn validate_plan(&self, selected: Variant) -> Result<(), String> {", """    fn validate_plan(&self, selected: Variant) -> Result<(), String> {
        if self.payload_bytes.is_some() && (
            self.payload_bytes != Some(4096) || !matches!(selected, Variant::B | Variant::E)
            || self.arm_a.generator != Generator::C1 || self.arm_b != self.arm_a
            || self.arm_a.marked || self.observation_sensors != Some(Sensors::Off)
            || !self.network.isolated() || self.control.pacer_cpu != Some(cpu::PACER_CPU)
            || !matches!(self.stage, Stage::Calibration | Stage::Aa | Stage::PolicyComparison)
            || (self.stage == Stage::Calibration && self.order != "ABBA")
        ) {
            return Err("unregistered clean C1 4 KiB profile".into());
        }""")
    adapt("    cfg.validate().expect", '''    if cfg.payload_bytes.is_some() {
        let keys = std::env::vars_os().map(|(key, _)| key.to_string_lossy().into_owned()).collect::<Vec<_>>();
        local_c1_182::clean_env(keys.iter().map(String::as_str)).expect("clean C1 environment");
        crate::c1_bundle::bind().expect("clean C1 sibling daemon");
    }
    cfg.validate().expect''')
    adapt("planned::payload(SEED, PAYLOAD_BYTES, 0)", "planned::payload(SEED, cfg.payload_bytes(), 0)")
    adapt('"payload_bytes":PAYLOAD_BYTES,"rate":RATE','"payload_bytes":cfg.payload_bytes(),"rate":RATE')
    adapt('("read", "owner", PAYLOAD_BYTES)','("read", "owner", cfg.payload_bytes())')
    adapt("        trace_root: &Path,", "        trace_root: Option<&Path>,")
    adapt("                ax42_read_trace: Some(trace_root.to_owned()),",
          "                ax42_read_trace: trace_root.map(Path::to_owned),")
    adapt("    let fixture = if let Some(trace_root) = trace_root {",
          "    let fixture = if cfg.kind == Kind::OwnerGet {")
    adapt("    let trace_root = (cfg.kind == Kind::OwnerGet).then(|| {",
          "    let trace_root = (cfg.kind == Kind::OwnerGet && cfg.payload_bytes.is_none()).then(|| {")
    adapt("    stop: StopGuard,", "    stop: StopGuard,\n    clean_boundary_stop: Option<&'a Path>,")
    adapt("        let phase = run_pair_phase(", """        if let Some(path) = self.clean_boundary_stop {
            local_c1_182::require_running(path, &self.stop.value)?;
        }
        let phase = run_pair_phase(""")
    adapt("        stop: StopGuard::start(cfg.control.stop_file.clone()),",
          """        stop: StopGuard::start(cfg.control.stop_file.clone()),
        clean_boundary_stop: if cfg.payload_bytes.is_some() {
            Some(cfg.control.stop_file.as_deref().ok_or("missing clean C1 stop file")?)
        } else { None },""")
    adapt("            let sensors = cfg.sensors_for(arm, true);", """            let transition = if cfg.payload_bytes.is_some() && warmup_passed {
                let (Some(fixture), Some(prior)) = (&fixture, &placement) else {
                    return Err("clean C1 lost its fixture".into());
                };
                let current = fixture.placement().await;
                let writes_at_window = Some(mutation_counts(&fixture.http,&fixture.cluster).await);
                local_c1_182::between(&writes_before,&writes_at_window,current.as_ref().ok()==Some(prior),
                    readiness_at_window.as_ref().is_some_and(ready),
                    local_c1_182::require_space(scratch) && local_c1_182::require_space(output))
            } else { Ok(()) };
            let transition_passed = transition.is_ok();
            if let Err(error) = transition {
                issue = Some(error);
            }
            let sensors = cfg.sensors_for(arm, true);""")
    adapt("if warmup_passed && readiness_at_window.as_ref().is_none_or(ready) {",
          "if warmup_passed && transition_passed && readiness_at_window.as_ref().is_none_or(ready) {")
    adapt("            let passed = phase_passed && stable", """            let reserve_after = cfg.payload_bytes.is_none()
                || (local_c1_182::require_space(scratch) && local_c1_182::require_space(output));
            if !reserve_after && issue.is_none() {
                issue = Some("clean C1 protected reserve is unavailable after drain".into());
            }
            let passed = reserve_after && phase_passed && stable""")

    for path, body in overlay.outputs.items():
        require(Path(path).parent == SUPPORT, "overlay scope")
        (tree / path).write_bytes(body.encode())
    with tarfile.open(PLACEMENT) as archive:
        placement = json.load(archive.extractfile("evidence/plan.json"))["placement"]
        roster = json.load(archive.extractfile("evidence/owners-reference.json"))["reference"]["roster"]
    (tree / SUPPORT / "c1_inputs.json").write_bytes(json.dumps(dict(placement=placement, roster=roster)).encode())
    for rust in ("c1_clean.rs","c1_bundle.rs"):
        shutil.copyfile(HERE / rust, tree / SUPPORT / rust)
    test_entry = tree / "crates/hydracache-server/tests/hc2_daemon_process.rs"
    original = test_entry.read_text(encoding="utf-8")
    binary = 'Path::new(env!("CARGO_BIN_EXE_hydracache-server"))'
    require(original.count(binary) == 3, "unexpected S2 executable call sites")
    anchor = "fn daemon_command("
    require(original.count(anchor) == 1, "unexpected S2 module location")
    changed_source = original.replace(binary, "c1_bundle::daemon()").replace(
        anchor, '#[path = "support/c1_bundle.rs"]\nmod c1_bundle;\n\n'+anchor)
    test_entry.write_text(changed_source, encoding="utf-8", newline="\n")
    after = contents()
    changed = {n: h for n,h in after.items() if before.get(n) != h}
    require(set(before) <= set(after) and set(changed) == {str(SUPPORT / n) for n in
            ("imap_od7_ax42.rs", "imap_od7_fixed_owners.rs", "c1_clean.rs", "c1_bundle.rs", "c1_inputs.json")}
            | {test_entry.relative_to(tree).as_posix()}, "overlay set")
    # Keep private fixture identities in the local evidence directory.
    composed = out / "composed"
    composed.mkdir()
    for path in changed:
        shutil.copyfile(tree / path, composed / Path(path).name)
    shutil.copyfile(Path(__file__), composed / "c1_build.py")
    unchanged_runtime = {str(SUPPORT / n): before[str(SUPPORT / n)] for n in PINNED_RUNTIME}
    sdk = {path: h for path,h in before.items() if path.startswith("crates/hydracache-client-hc2/")}
    require(bool(sdk), "SDK path missing")
    save(out / "assembly.json", dict(source_sha256=SOURCE_SHA, placement_sha256=PLACEMENT_SHA,
         source_files=len(before), lock_sha256=before["Cargo.lock"], changed=changed,
         installer_sha256=sha(Path(__file__)), unchanged_runtime=unchanged_runtime,
         unchanged_sdk=sdk, scheduled_gets=0, issued_gets=0, execution_authorized=False))


def run(out, jobs):
    require(sys.platform == "linux" and os.geteuid() != 0, "non-root Linux")
    require(out.is_relative_to(BRANCH), "output scope")
    out.mkdir()
    require(shutil.disk_usage(out).free > (3 << 30), "workspace reserve")
    env = {key: value for key,value in os.environ.items()
           if not key.startswith(("HC_", "HYDRACACHE_", "OD7_", "RUST", "CARGO_"))}
    with tempfile.TemporaryDirectory(prefix="od7-c1-182-") as work:
        temp = Path(work)
        tree = temp / "src"
        assemble(tree, out)
        env.update(PATH=f'{Path.home() / ".cargo/bin"}:{env["PATH"]}', RUSTUP_TOOLCHAIN="1.94.0",
                   CARGO_NET_OFFLINE="true", CARGO_INCREMENTAL="0", CARGO_PROFILE_TEST_DEBUG="0",
                   CARGO_BUILD_JOBS=str(jobs), CARGO_TARGET_DIR=str(temp/"target"))
        cmd = ["cargo", "test", "--locked", "--offline", "-p", "hydracache-server",
               "--features", "od7-read-trace", "--test", "hc2_daemon_process", "--no-run",
               "--message-format=json-render-diagnostics"]
        with (out/"toolchain.log").open("xb") as log:
            for tool in ("rustc", "cargo"):
                subprocess.run([tool,"--version"], cwd=tree, env=env, stdout=log, check=True)
        with (out/"build.jsonl").open("xb") as stdout, (out/"build.stderr").open("xb") as stderr:
            subprocess.run(cmd, cwd=tree, env=env, stdout=stdout, stderr=stderr, check=True)
        entries = [json.loads(line) for line in (out/"build.jsonl").read_text().splitlines()]
        bins = {}
        for rust_name, filename in (("hc2_daemon_process","harness"),("hydracache-server","daemon")):
            exe, = {Path(row["executable"]) for row in entries if row.get("executable")
                    and row["target"]["name"] == rust_name}
            require(exe.is_relative_to(temp/"target") and not exe.is_symlink(), "outside target")
            with exe.open("rb") as binary:
                require(binary.read(4) == b"\x7fELF", "not a Linux executable")
            bins[filename] = dict(sha256=sha(exe), bytes=exe.stat().st_size)
            shutil.copyfile(exe, out/filename)
            require(sha(out/filename) == bins[filename]["sha256"], "copy mismatch")
        names = {case:"imap_od7::h4_ax42::local_c1_182::"+case for case in CASES}
        save(out/"build.json",dict(assembly_sha256=sha(out/"assembly.json"),cargo=cmd,
             binaries=bins, cases=names))


if __name__ == "__main__":
    cli = ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--jobs", type=int, default=3, choices=range(1,9))
    args = cli.parse_args()
    run(args.out.resolve(), args.jobs)
