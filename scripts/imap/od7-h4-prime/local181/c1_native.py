"""Assemble and execute only C1 §181 tests in an isolated offline Linux copy."""

import argparse
from hashlib import file_digest
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
BRANCH = ROOT / "target/od7-pipeline-075/section-181/c1"
SUPPORT = Path("crates/hydracache-server/tests/support")
LIMIT = 1536 * (1 << 20)
CAPS = ("local181_full", "local181_legacy128", "local181_refusals")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def save(path, data):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")


def patch(path, changes):
    body = path.read_text(encoding="utf-8")
    for old, new in changes:
        require(body.count(old) == 1, f"test overlay anchor {path.name}: {old[:80]!r}")
        body = body.replace(old, new)
    path.write_text(body, encoding="utf-8", newline="\n")


def assemble(tree, out):
    installer = HERE.parent / "prepare179/native.py"
    spec = importlib.util.spec_from_file_location("c1_sealed_source", installer)
    stage179 = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stage179)
    preserved = out / "sealed"
    preserved.mkdir()
    stage179.assemble(tree, preserved)
    folder = tree / SUPPORT
    patch(folder / "imap_od7_ax42.rs", [
        ('#[path = "c1_export.rs"]\nmod local_plan_179;',
         '#[path = "c1_native.rs"]\nmod local_c1_181;'),
        ("    observation_sensors: Option<Sensors>,", "    observation_sensors: Option<Sensors>,\n"
         "    payload_bytes: Option<usize>,"),
        ("impl Config {", """impl Config {
    fn payload_bytes(&self) -> usize {
        self.payload_bytes.unwrap_or(PAYLOAD_BYTES)
    }
"""),
        ('                        if let Some(sensors) = self.observation_sensors {',
         '                        if let Some(size) = self.payload_bytes {\n'
         '                            dispatch["payload_bytes"] = json!(size);\n'
         '                        }\n'
         '                        if let Some(sensors) = self.observation_sensors {'),
        ("    fn validate_plan(&self, selected: Variant) -> Result<(), String> {",
         """    fn validate_plan(&self, selected: Variant) -> Result<(), String> {
        if self.payload_bytes.is_some() && (
            self.payload_bytes != Some(4096) || !matches!(selected, Variant::B | Variant::E)
            || self.arm_a.generator != Generator::C1 || self.arm_b != self.arm_a
            || self.arm_a.marked || self.observation_sensors != Some(Sensors::Off)
            || !self.network.isolated() || self.control.pacer_cpu != Some(cpu::PACER_CPU)
            || !matches!(self.stage, Stage::Calibration | Stage::Aa | Stage::PolicyComparison)
            || (self.stage == Stage::Calibration && self.order != "ABBA")
        ) {
            return Err("unregistered C1 4 KiB model profile".into());
        }"""),
        ("        observation_sensors: None,", "        observation_sensors: None,\n        payload_bytes: None,"),
        ("planned::payload(SEED, PAYLOAD_BYTES, 0)", "planned::payload(SEED, cfg.payload_bytes(), 0)"),
        ('"payload_bytes":PAYLOAD_BYTES,"rate":RATE', '"payload_bytes":cfg.payload_bytes(),"rate":RATE'),
        ('("read", "owner", PAYLOAD_BYTES)', '("read", "owner", cfg.payload_bytes())'),
    ])
    patch(folder / "imap_od7_planned.rs", [
        ("const KEY_WAIT:", '#[path = "c1_sdk181.rs"]\nmod c1_test_sdk;\n'
         "pub(super) use c1_test_sdk::OfflineSdk181;\n\nconst KEY_WAIT:"),
        ("            clients: clients.to_vec(),", "            clients: clients.to_vec(),\n"
         "            offline181: None,"),
        ("    clients: Vec<Hc2Client>,", "    clients: Vec<Hc2Client>,\n    offline181: Option<OfflineSdk181>,"),
        ("impl Run {\n    pub(super) async fn operation", """impl Run {
    pub(super) fn with_offline_sdk181(plan: &CellPlan<'_>, sdk: OfflineSdk181) -> Arc<Self> {
        let mut run = Self::new(plan, &[]);
        Arc::get_mut(&mut run).expect("no shared Run yet").offline181 = Some(sdk);
        run
    }

    pub(super) async fn operation"""),
        ("        let client = &self.clients[slot.endpoint];", "        let client = || &self.clients[slot.endpoint];"),
        ("""                let result = client.get(key, None).await;
                row.primary.reply_ns = Some(ns(start.elapsed()));
                let got = result
                    .map_err(|error| Issue::sdk(error, false))?
                    .ok_or(Issue::MissingValue)?;
                row.observed_value_sha256 = Some(crate::sha256_hex(&got.value));
                if got.value != value(0) {""", """                let result = match &self.offline181 {
                    Some(sdk) => sdk.get(slot.id, slot.endpoint, &key).await,
                    None => client().get(key, None).await
                        .map(|got| got.map(|reply| reply.value))
                        .map_err(|error| Issue::sdk(error, false)),
                };
                row.primary.reply_ns = Some(ns(start.elapsed()));
                let got = result?.ok_or(Issue::MissingValue)?;
                row.local181_value_bytes = Some(got.len());
                row.observed_value_sha256 = Some(crate::sha256_hex(&got));
                if got != value(0) {"""),
        ("                    client.put(key, value, None, None).await",
         "                    client().put(key, value, None, None).await"),
        ("                    client.delete(key, None).await", "                    client().delete(key, None).await"),
        ("                    client.remove_if_value(key.clone(), expected, None).await",
         "                    client().remove_if_value(key.clone(), expected, None).await"),
        ("                    client\n                        .compare_and_set", "                    client()\n                        .compare_and_set"),
        ("                    let result = client.put(key, replacement, None, None).await;",
         "                    let result = client().put(key, replacement, None, None).await;"),
        ("let result = client.batch_outcomes(operations, None).await;",
         "let result = client().batch_outcomes(operations, None).await;"),
    ])
    patch(folder / "imap_od7_measurement.rs", [
        ("    pub(super) observed_value_sha256: Option<String>,",
         "    pub(super) observed_value_sha256: Option<String>,\n"
         "    #[serde(skip_serializing_if = \"Option::is_none\")]\n"
         "    pub(super) local181_value_bytes: Option<usize>,"),
        ("            observed_value_sha256: None,", "            observed_value_sha256: None,\n"
         "            local181_value_bytes: None,"),
    ])
    for name in ("c1_native.rs", "c1_sdk181.rs"):
        shutil.copyfile(HERE / name, folder / name)
    sealed = json.loads((preserved / "assembly.json").read_text())
    changed = {Path(path).name: sha(tree / path) for path in sealed["changed_test_files"]}
    changed.update({name: sha(folder / name) for name in (
        "imap_od7_ax42.rs", "imap_od7_planned.rs", "imap_od7_measurement.rs", "c1_native.rs", "c1_sdk181.rs")})
    composed = out / "composed"
    composed.mkdir()
    shutil.copyfile(Path(__file__), composed / "c1_native.py")
    for name in changed:
        if name.endswith(".rs"):
            shutil.copyfile(folder / name, composed / name)
    save(out / "assembly.json", {
        "source_sha256": stage179.SEAL, "placement_sha256": stage179.PRIOR,
        "installer_sha256": sha(Path(__file__)), "lock_sha256": sha(tree / "Cargo.lock"),
        "composed_support_file_sha256": changed, "network": False, "issued_gets": 0,
    })


def checked(args, cwd, env, log_path):
    with log_path.open("xb") as log:
        subprocess.run(args, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)


def check_path(out):
    require(sys.platform == "linux" and os.geteuid() != 0, "non-root Linux only")
    require(out.is_relative_to(BRANCH), "output location")


def build(out):
    check_path(out)
    out.mkdir()
    require(shutil.disk_usage(out).free > (3 << 30), "workspace reserve")
    with tempfile.TemporaryDirectory(prefix="od7-c1-181-") as work:
        temp = Path(work)
        tree = temp / "src"
        assemble(tree, out)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HC_", "HYDRACACHE_", "OD7_"))}
        env.update(PATH=f'{Path.home() / ".cargo/bin"}:{env["PATH"]}', CARGO_NET_OFFLINE="true",
                   CARGO_INCREMENTAL="0", CARGO_PROFILE_TEST_DEBUG="0", CARGO_PROFILE_DEV_DEBUG="0",
                   CARGO_BUILD_JOBS="5", CARGO_TARGET_DIR=str(temp / "target"),
                   RUSTUP_TOOLCHAIN="1.94.0")
        checked(["rustc", "--version"], tree, env, out / "rust-version.log")
        args = ["cargo", "test", "--locked", "--offline", "--config",
                "profile.test.package.sha2.opt-level=3", "-p", "hydracache-server",
                "--features", "od7-read-trace", "--test", "hc2_daemon_process", "--no-run",
                "--message-format=json-render-diagnostics"]
        log = out / "build.jsonl"
        with log.open("xb") as stdout, (out / "build-error.log").open("xb") as stderr:
            subprocess.run(args, cwd=tree, env=env, stdout=stdout, stderr=stderr, check=True)
        records = [json.loads(line) for line in log.read_text().splitlines()]
        exe, = [Path(row["executable"]) for row in records if row.get("executable")
                and row["target"]["name"] == "hc2_daemon_process"]
        require(exe.resolve().is_relative_to(temp / "target"), "test executable outside build")
        exe_hash = sha(exe)
        checked([exe, "--list"], tree, env, out / "test-catalog.log")
        tests = {line.split(": test")[0].split("::")[-1]: line.split(": test")[0]
                 for line in (out / "test-catalog.log").read_text().splitlines()
                 if "::local_c1_181::" in line}
        require(set(tests) == set(CAPS), "unexpected test selection")
        save(out / "commands.json", {"build": args, "tests": [
            ["<test-executable>", "--exact", tests[name], "--include-ignored", "--test-threads=1"]
            for name in CAPS], "test_executable_sha256": exe_hash})
        save(out / "build-receipt.json", {"test_executable_sha256": exe_hash,
             "assembly_sha256": sha(out / "assembly.json"), "tests": tests})
        require(exe.stat().st_size < LIMIT, "test executable exceeds output cap")
        shutil.copyfile(exe, out / "native-test")
        require(sha(out / "native-test") == exe_hash, "archived test executable differs")


def execute(out):
    check_path(out)
    receipt_path = out / "build-receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    require(receipt["assembly_sha256"] == sha(out / "assembly.json"), "different assembly")
    assembly = json.loads((out / "assembly.json").read_text(encoding="utf-8"))
    require(assembly["installer_sha256"] == sha(out / "composed/c1_native.py") == sha(Path(__file__)),
            "different test driver")
    exe_hash = receipt["test_executable_sha256"]
    require(sha(out / "native-test") == exe_hash, "archived test executable differs")
    tests = receipt["tests"]
    require(set(tests) == set(CAPS) and all(tests[name] ==
            f"imap_od7::h4_ax42::local_c1_181::{name}" for name in CAPS), "unexpected test selection")
    export = out / "export"
    export.mkdir()
    build_sha = sha(receipt_path)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HC_", "HYDRACACHE_", "OD7_"))}
    env.update(OD7_EXPORT_181=str(export), OD7_EXE_SHA_181=exe_hash, OD7_BUILD_SHA_181=build_sha)
    outcomes = {}
    with tempfile.TemporaryDirectory(prefix="od7-c1-181-run-") as raw:
        temp = Path(raw)
        shutil.copyfile(out / "native-test", temp / "native-test")
        exe = temp / "native-test"
        exe.chmod(0o700)
        for name in ("local181_legacy128", "local181_refusals", "local181_full"):
            print(f"run {name}", flush=True)
            with (out / f"{name}.log").open("xb") as log:
                result = subprocess.run([exe, "--exact", tests[name], "--include-ignored",
                                         "--test-threads=1"], cwd=temp, env=env, stdout=log,
                                        stderr=subprocess.STDOUT, check=False)
                outcomes[name] = result.returncode
        require(sha(exe) == exe_hash, "test executable changed")
    artifacts = {str(f.relative_to(export)): {"bytes": f.stat().st_size, "sha256": sha(f)}
                 for f in sorted(export.rglob("*")) if f.is_file()}
    require(sum(entry["bytes"] for entry in artifacts.values()) + (out / "native-test").stat().st_size < LIMIT,
            "output exceeds cap")
    save(out / "manifest.json", {"files": artifacts, "build_sha256": build_sha,
                                "test_executable_sha256": exe_hash, "outcomes": outcomes, "issued_gets": 0})
    require(not any(outcomes.values()), "native tests failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build-only", action="store_true")
    mode.add_argument("--execute", action="store_true")
    opts = parser.parse_args()
    out = opts.output.resolve()
    if not opts.execute:
        build(out)
    if not opts.build_only:
        execute(out)
