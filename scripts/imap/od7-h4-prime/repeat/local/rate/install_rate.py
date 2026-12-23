"""Install the §164 rate controls into a verified, disposable fixture source tree."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile


FIXTURE = Path("crates/hydracache-server/tests/support/imap_od7_ax42.rs")
INPUT_SHA256 = "45f0a09c02d90492edda66ccde8006f25eeab552889382d2324cac4939416399"
STABLE_TERM_REFUSAL = "local rate diagnostic expected stable election term 1"
RATE_GUARD = """
    fn diagnostic_rate(&self, raw: Option<&std::ffi::OsStr>, local: bool) -> Result<f64, String> {
        if raw.is_none() && !local {
            // The offline registration unit tests still exercise the historical profile.
            return Ok(RATE);
        }
        if !local
            || !matches!(self.network, Network::LocalLoopback)
            || self.quickack_variant != Some(Variant::E)
            || !matches!(self.stage, Stage::Aa)
            || self.observation_sensors != Some(Sensors::Off)
            || self.arm_a.generator != Generator::Linux
            || self.arm_b.generator != Generator::Linux
            || self.arm_a.marked
            || self.arm_b.marked
            || (self.operations_per_block, self.warmup_operations) != (FULL_COUNT, SHORT_COUNT)
        {
            return Err("rate diagnostic requires the full local unmarked E/Linux control".into());
        }
        match raw.and_then(std::ffi::OsStr::to_str) {
            Some("100") => Ok(RATE),
            Some("50") => Ok(RATE / 2.0),
            _ => Err("HC_OD7_RATE_PERCENT must be 100 or 50 for local rate diagnostics".into()),
        }
    }

    fn registered_rate(&self) -> Result<f64, String> {
        let raw = std::env::var_os("HC_OD7_RATE_PERCENT");
        self.diagnostic_rate(raw.as_deref(), self.local_diagnostic())
    }
"""
RUST_TEST = """
#[test]
fn local_rate_registration_accepts_only_full_unmarked_linux_and_binds_both_windows() {
    let arm = json!({"generator":"linux","marked":false});
    let config = json!({
        "schema_version":2,"quickack_variant":Variant::E,"kind":"owner_get","stage":"aa",
        "arm_a":arm,"arm_b":arm,"order":"ABBABAAB","observation_sensors":"off",
        "operations_per_block":FULL_COUNT,"warmup_operations":SHORT_COUNT,
        "evidence_dir":"/evidence","private_root":"/private","network":{"kind":"local_loopback"}
    });
    let config: Config = serde_json::from_value(config).unwrap();
    let full = config.diagnostic_rate(Some(std::ffi::OsStr::new("100")), true).unwrap();
    let half = config.diagnostic_rate(Some(std::ffi::OsStr::new("50")), true).unwrap();
    assert_eq!(full, RATE);
    assert_eq!(half * 2.0, full);
    assert!(config.diagnostic_rate(None, true).is_err());
    for bad in ["", " 50", "050", "51", "50.0", "0"] {
        assert!(config.diagnostic_rate(Some(std::ffi::OsStr::new(bad)), true).is_err());
    }
    assert!(config.diagnostic_rate(Some(std::ffi::OsStr::new("50")), false).is_err());
    let full = config.fixed_blocks(full);
    let half = config.fixed_blocks(half);
    assert_eq!(full.len(), 16);
    for (full, half) in full.iter().zip(&half) {
        let mut copy = json!(full);
        assert_eq!(full.dispatch["rate"], json!(RATE));
        assert_eq!(half.dispatch["rate"], json!(RATE / 2.0));
        copy["dispatch"]["rate"] = json!(RATE / 2.0);
        assert_eq!(copy, json!(half));
    }
}
"""


def digest(content):
    return hashlib.sha256(content).hexdigest()


def replace_once(contents, old, new):
    if contents.count(old) != 1:
        raise ValueError(f"fixture anchor must appear once: {old!r}")
    return contents.replace(old, new)


def transform(contents):
    edits = [
        (
            "    fn fixed_blocks(&self) -> Vec<fixed_owners::Block> {",
            RATE_GUARD + "\n    fn fixed_blocks(&self, rate: f64) -> Vec<fixed_owners::Block> {",
        ),
        (".then_some(RATE)", ".then_some(rate)"),
        (
            "    Ok(cfg.fixed_blocks())",
            "    let rate = cfg.registered_rate()?;\n    Ok(cfg.fixed_blocks(rate))",
        ),
        ("assert_eq!(cfg.fixed_blocks(), blocks);", "assert_eq!(cfg.fixed_blocks(RATE), blocks);"),
        ("\nstruct StopGuard {", RUST_TEST + "\nstruct StopGuard {"),
        ("struct BlockExecutor<'a> {", "struct BlockExecutor<'a> {\n    rate: f64,"),
        ("Mode::Paced { rate: RATE }", "Mode::Paced { rate: self.rate }"),
        ("timer.begin(clock, count, RATE)?;", "timer.begin(clock, count, self.rate)?;"),
        ("AbsolutePacer::start_on(clock, count, RATE, pacer_cpu)",
         "AbsolutePacer::start_on(clock, count, self.rate, pacer_cpu)"),
        (
            "    cfg: &Config,\n    scratch: &Path,",
            "    cfg: &Config,\n    rate: f64,\n    scratch: &Path,",
        ),
        ("    let blocks = cfg.fixed_blocks();", "    let blocks = cfg.fixed_blocks(rate);"),
        (
            '            admission.check("stable", &fixture.cluster, &[]).await?',
            '            let stable = admission.check("stable", &fixture.cluster, &[]).await?;\n'
            '            if stable.leader.term != 1 {\n'
            f'                return Err("{STABLE_TERM_REFUSAL}".into());\n'
            '            }\n'
            '            stable',
        ),
        ('"payload_bytes":PAYLOAD_BYTES,"rate":RATE,', '"payload_bytes":PAYLOAD_BYTES,"rate":rate,'),
        ('"qualification":false, "local_experiment":162',
         '"qualification":false, "local_experiment":164, "rate_percent":rate_percent(rate)'),
        ("    let runner = BlockExecutor {\n        processes,",
         "    let runner = BlockExecutor {\n        rate,\n        processes,"),
        (
            "pub(crate) async fn run() {",
            "fn rate_percent(rate: f64) -> u32 {\n"
            "    if rate == RATE { 100 } else { 50 }\n"
            "}\n\n"
            "pub(crate) async fn run() {",
        ),
        (
            '    cfg.validate().expect("local loopback preflight");',
            '    cfg.validate().expect("local loopback preflight");\n'
            '    let rate = cfg.registered_rate().expect("registered local rate profile");',
        ),
        ("        &cfg,\n        scratch.path(),", "        &cfg,\n        rate,\n        scratch.path(),"),
        ('"private_roots_retained":cfg.network.isolated()', '"private_roots_retained":cfg.network.isolated(),\n'
         '        "rate_percent":rate_percent(rate)'),
    ]
    for old, new in edits:
        contents = replace_once(contents, old, new)
    return contents


def install(source, receipt=None):
    if source.is_symlink() or source.name != "src" or not source.is_absolute():
        raise ValueError("use an absolute disposable src directory")
    source = source.resolve(strict=True)
    target = source / FIXTURE
    if (source / ".git").exists() or not target.is_file() or target.resolve() != target:
        raise ValueError("expected an ordinary fixture in a disposable source copy")
    if receipt is not None and (receipt.exists() or receipt.is_symlink()):
        raise FileExistsError(receipt)

    original = target.read_bytes()
    if digest(original) != INPUT_SHA256:
        raise ValueError("input file differs from the original buffer03 overlay")
    updated = transform(original.decode("utf8")).encode("utf8")

    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        replacement = Path(temp) / target.name
        replacement.write_bytes(updated)
        replacement.chmod(target.stat().st_mode & 0o777)
        replacement.replace(target)

    note = {
        "input_sha256": INPUT_SHA256,
        "output_sha256": digest(updated),
        "file": FIXTURE.as_posix(),
        "rate_variable": "HC_OD7_RATE_PERCENT",
        "rate_percent": [100, 50],
        "stable_term_before_preload": 1,
    }
    if receipt is not None:
        with receipt.open("x", encoding="utf8", newline="\n") as file:
            file.write(json.dumps(note, indent=2, sort_keys=True) + "\n")
    return note


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("--receipt", type=Path)
    args = cli.parse_args()
    print(json.dumps(install(args.source, args.receipt), sort_keys=True))
