use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use super::monotonic_ns;

pub(super) const MIB: u64 = 1024 * 1024;

pub(super) struct Diagnostic {
    pub root: PathBuf,
    pub clock_identity: Value,
}

impl Diagnostic {
    pub(super) fn from_env(evidence: &Path, private: &Path) -> Result<Option<Self>, String> {
        Self::from_env_paths(evidence, private, false)
    }

    #[cfg(feature = "od7-r9")]
    pub(super) fn from_local_env(evidence: &Path, private: &Path) -> Result<Self, String> {
        Self::from_env_paths(evidence, private, true)?
            .ok_or_else(|| "local H6 requires OD7_156_DIR".into())
    }

    fn from_env_paths(
        evidence: &Path,
        private: &Path,
        allow_pending_private: bool,
    ) -> Result<Option<Self>, String> {
        let Some(path) = std::env::var_os("OD7_156_DIR").map(PathBuf::from) else {
            return Ok(None);
        };
        if !validate_absolute(&path) {
            return Err("§156 diagnostics require an absolute directory".into());
        }
        let root = path.canonicalize().map_err(|error| error.to_string())?;
        let private = match private.canonicalize() {
            Ok(path) => path,
            Err(error)
                if allow_pending_private
                    && error.kind() == std::io::ErrorKind::NotFound
                    && fs::symlink_metadata(private)
                        .is_err_and(|error| error.kind() == std::io::ErrorKind::NotFound) =>
            {
                private
                    .parent()
                    .ok_or("missing private volume")?
                    .canonicalize()
                    .map_err(|error| error.to_string())?
                    .join(
                        private
                            .file_name()
                            .ok_or("missing private directory name")?,
                    )
            }
            Err(error) => return Err(error.to_string()),
        };
        let evidence = evidence.canonicalize().map_err(|error| error.to_string())?;
        if !root.is_dir()
            || root.starts_with(&private)
            || private.starts_with(&root)
            || root.starts_with(&evidence)
            || evidence.starts_with(&root)
            || command(
                "findmnt",
                &[
                    "-n",
                    "-o",
                    "FSTYPE",
                    "--target",
                    root.to_str().ok_or("non-UTF8 §156 directory")?,
                ],
            )?
            .trim()
                != "tmpfs"
        {
            return Err("§156 diagnostics require a separate tmpfs directory".into());
        }
        let uuid = fs::read_to_string("/proc/sys/kernel/random/boot_id")
            .map_err(|error| error.to_string())?;
        let time_namespace =
            fs::read_link("/proc/self/ns/time").map_err(|error| error.to_string())?;
        Ok(Some(Self {
            root,
            clock_identity: json!({"clock":"CLOCK_MONOTONIC","boot_id":uuid.trim(),
                "time_namespace":time_namespace}),
        }))
    }

    pub(super) fn retain_native_markers(
        &self,
        trace_root: &Path,
        fixture_passed: bool,
    ) -> Result<(), String> {
        let mut files = Vec::new();
        let mut errors = Vec::new();
        for slot in 0..3 {
            let dir = trace_root.join(format!("member-{slot}"));
            let name = format!("h4-member-{slot}.tsv");
            let receipt = copy_marker_tsv(&dir.join("od7-read-trace.tsv"), &self.root.join(&name));
            let (bytes, rows, complete_last_row, sha256) = match receipt {
                Ok(value) => value,
                Err(error) => {
                    errors.push(json!({"slot":slot,"issue":error.kind().to_string()}));
                    continue;
                }
            };
            let last_ack = fs::read_to_string(dir.join("ack")).ok().and_then(|raw| {
                let (epoch, rest) = raw.split_once('\t')?;
                let (enabled, _) = rest.split_once('\t')?;
                let request = format!("{epoch}\t{enabled}");
                Some(
                    json!({"epoch":epoch.parse::<u64>().ok()?, "enabled":enabled == "1",
                    "receipt":trace_receipt(&raw, &request)?}),
                )
            });
            let matches_final_ack = last_ack.as_ref().is_some_and(|ack| {
                ack["enabled"] == false && ack["receipt"]["total_file_bytes"] == bytes
            });
            if !complete_last_row || !matches_final_ack {
                errors
                    .push(json!({"slot":slot,"issue":"missing or mismatched final byte boundary"}));
            }
            files.push(json!({"slot":slot,"file":name,"bytes":bytes,
                "rows":rows,"complete_last_row":complete_last_row,"sha256":sha256,
                "last_ack":last_ack,"matches_final_ack":matches_final_ack}));
        }
        write_json(
            &self.root.join("h4-native-seal.json"),
            &json!({"schema_version":1,"fixture_passed":fixture_passed,"files":files,
                "errors":errors,"gate_receipts":"h4-gate-NNN.json"}),
        )?;
        if fixture_passed && !errors.is_empty() {
            return Err("§156 raw H4 marker export is incomplete".into());
        }
        Ok(())
    }
}

fn copy_marker_tsv(source: &Path, destination: &Path) -> std::io::Result<(u64, u64, bool, String)> {
    if !fs::symlink_metadata(source)?.is_file() {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    let mut source = File::open(source)?;
    let mut destination = File::create_new(destination)?;
    let mut bytes = 0;
    let mut rows = 0;
    let mut last = b'\n';
    let mut hash = Sha256::new();
    let mut buffer = [0; 32 * 1024];
    loop {
        let count = source.read(&mut buffer)?;
        if count == 0 {
            break;
        }
        let chunk = &buffer[..count];
        destination.write_all(chunk)?;
        hash.update(chunk);
        bytes += count as u64;
        rows += chunk.iter().filter(|&&byte| byte == b'\n').count() as u64;
        last = chunk[count - 1];
    }
    destination.flush()?;
    Ok((
        bytes,
        rows,
        last == b'\n',
        crate::hex_digest(&hash.finalize()),
    ))
}

#[test]
fn raw_marker_export_preserves_records_before_an_incomplete_last_row() {
    let root = tempfile::tempdir().unwrap();
    let input = root.path().join("input.tsv");
    let output = root.path().join("output.tsv");
    let bytes = b"1\tknown\txyz\n2\tunfiltered\tabc\n3\tpartial";
    fs::write(&input, bytes).unwrap();
    let receipt = copy_marker_tsv(&input, &output).unwrap();
    assert_eq!(
        receipt,
        (bytes.len() as u64, 2, false, crate::sha256_hex(bytes))
    );
    assert_eq!(fs::read(&output).unwrap().as_slice(), bytes);
    assert_eq!(
        copy_marker_tsv(&input, &output).unwrap_err().kind(),
        std::io::ErrorKind::AlreadyExists
    );
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Control {
    pub stop_file: Option<PathBuf>,
    pub placement_request: Option<PathBuf>,
    pub placement_ready: Option<PathBuf>,
    pub placement_post_request: Option<PathBuf>,
    pub placement_post_ready: Option<PathBuf>,
    pub pacer_cpu: Option<usize>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Network {
    LocalLoopback,
    PrivateNetns {
        namespace_inode: u64,
        host_namespace_inode: u64,
        netem_hook: PathBuf,
    },
}

pub(super) fn write_json(path: &Path, value: &impl Serialize) -> Result<(), String> {
    let staging = path.with_extension("incoming");
    let mut file = File::create_new(&staging).map_err(|error| error.to_string())?;
    let result = serde_json::to_writer(&mut file, value)
        .map_err(|error| error.to_string())
        .and_then(|()| file.flush().map_err(|error| error.to_string()));
    drop(file);
    let result =
        result.and_then(|()| fs::hard_link(&staging, path).map_err(|error| error.to_string()));
    let removed = fs::remove_file(staging).map_err(|error| error.to_string());
    result.and(removed)
}

pub(super) fn command(name: &str, args: &[&str]) -> Result<String, String> {
    let output = Command::new(name)
        .args(args)
        .output()
        .map_err(|error| format!("{name} could not start: {error}"))?;
    if !output.status.success() {
        return Err(format!("{name} failed: {}", output.status));
    }
    String::from_utf8(output.stdout).map_err(|_| format!("{name} did not emit UTF-8"))
}

pub(super) fn space(path: &Path, reserve: u64) -> Result<u64, String> {
    let available = fs2::available_space(path).map_err(|error| error.to_string())?;
    if available < reserve {
        return Err(format!(
            "free space {available} is below required {reserve}"
        ));
    }
    Ok(available)
}

pub(super) fn validate_absolute(path: &Path) -> bool {
    path.is_absolute()
        && !path
            .components()
            .any(|component| component == std::path::Component::ParentDir)
}

impl Network {
    pub(super) fn validate(&self, fixture: &Path) -> Result<(), String> {
        if let Self::PrivateNetns {
            namespace_inode,
            host_namespace_inode,
            netem_hook,
        } = self
        {
            let actual = fs::metadata("/proc/self/ns/net")
                .map_err(|e| e.to_string())?
                .ino();
            let links: Vec<Value> = serde_json::from_str(&command("ip", &["-j", "link", "show"])?)
                .map_err(|e| e.to_string())?;
            if actual != *namespace_inode
                || actual == *host_namespace_inode
                || links.len() != 1
                || links[0]["ifname"] != "lo"
                || !links[0]["flags"]
                    .as_array()
                    .is_some_and(|flags| flags.contains(&json!("UP")))
                || command("ip", &["-j", "route", "show", "default"])?.trim() != "[]"
            {
                return Err("isolated active loopback namespace was not established".into());
            }
            if !validate_absolute(netem_hook)
                || fs::read(netem_hook).map_err(|e| e.to_string())?
                    != include_bytes!("../../../../scripts/imap/od7-netem.sh")
            {
                return Err("netem hook differs from frozen repository input".into());
            }
            let filesystem = command(
                "findmnt",
                &[
                    "-n",
                    "-o",
                    "FSTYPE",
                    "--target",
                    fixture.to_str().ok_or("non-UTF8 fixture location")?,
                ],
            )?;
            if filesystem.trim() != "ext4" {
                return Err("fixture journals require ext4".into());
            }
        }
        Ok(())
    }

    pub(super) fn isolated(&self) -> bool {
        matches!(self, Self::PrivateNetns { .. })
    }
}

pub(super) fn tc_snapshot() -> Result<Value, String> {
    let psched = fs::read_to_string("/proc/net/psched").map_err(|e| e.to_string())?;
    let qdisc_json_text = command("tc", &["-s", "-j", "qdisc", "show", "dev", "lo"])?;
    let qdisc: Value = serde_json::from_str(&qdisc_json_text).map_err(|e| e.to_string())?;
    let active = qdisc
        .as_array()
        .is_some_and(|rows| rows.iter().any(|row| row["handle"] == "1:"));
    let (filters, filter_text): (Value, String) = if active {
        (
            serde_json::from_str(&command(
                "tc",
                &["-s", "-j", "filter", "show", "dev", "lo", "parent", "1:"],
            )?)
            .map_err(|e| e.to_string())?,
            command("tc", &["filter", "show", "dev", "lo", "parent", "1:"])?,
        )
    } else {
        (json!([]), String::new())
    };
    let qdisc_text = command("tc", &["-s", "qdisc", "show", "dev", "lo"])?;
    let packets = netem_packet_count(&qdisc_text);
    Ok(
        json!({"qdisc":qdisc,"qdisc_json_text":qdisc_json_text,"psched":psched,
        "filters":filters,"qdisc_text":qdisc_text,
        "filter_text":filter_text,"netem_packets":packets,"sample_mono_ns":monotonic_ns()}),
    )
}

fn netem_packet_count(qdisc_text: &str) -> Option<u64> {
    qdisc_text
        .lines()
        .skip_while(|line| !line.starts_with("qdisc netem 40: "))
        .nth(1)
        .and_then(|line| {
            let mut fields = line.split_whitespace();
            if fields.next()? != "Sent" {
                return None;
            }
            fields.next()?;
            if fields.next()? != "bytes" {
                return None;
            }
            let packets = fields.next()?.parse().ok()?;
            (fields.next()? == "pkt").then_some(packets)
        })
}

pub(super) struct Netem<'a> {
    hook: Option<&'a Path>,
    output: &'a Path,
    applied: Option<(ExpectedNetem, u64)>,
}

const NETEM_DELAY_US: u64 = 100;

#[cfg(test)]
#[path = "imap_od7_ax42_netem_tests.rs"]
mod netem_tests;

struct ExpectedNetem {
    tick_ns: u64,
    delay_ns: u64,
    ports: [u16; 3],
}

fn psched_tick_ns(raw: &str) -> Option<u64> {
    let words = raw
        .split_whitespace()
        .map(|word| {
            (word.len() == 8).then_some(())?;
            u64::from_str_radix(word, 16).ok()
        })
        .collect::<Option<Vec<_>>>()?;
    let &[ticks_to_us, us_to_ticks, resolution, _] = words.as_slice() else {
        return None;
    };
    // This is the scale attested by the AX42 no-load preflight.
    if (ticks_to_us, us_to_ticks, resolution) != (1000, 64, 1_000_000) {
        return None;
    }
    let numerator = 1_000_000_000 * us_to_ticks;
    let denominator = ticks_to_us * resolution;
    let tick_ns = numerator / denominator;
    (tick_ns * denominator == numerator).then_some(tick_ns)
}

fn exact_seconds_ns(raw: &serde_json::value::RawValue, expected_ns: u64) -> Option<()> {
    let number = raw.get();
    let (mantissa, exponent) = match number.split_once(['e', 'E']) {
        Some((mantissa, exponent)) => (mantissa, exponent.parse::<i32>().ok()?),
        None => (number, 0),
    };
    let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    if whole.is_empty()
        || !whole
            .bytes()
            .chain(fraction.bytes())
            .all(|byte| byte.is_ascii_digit())
    {
        return None;
    }
    let digits = format!("{whole}{fraction}").parse::<u128>().ok()?;
    let scale = exponent
        .checked_add(9)?
        .checked_sub(i32::try_from(fraction.len()).ok()?)?;
    let expected = u128::from(expected_ns);
    let factor = 10_u128.checked_pow(scale.unsigned_abs())?;
    // Compare the exact decimal rational in the same integer unit.
    let equal = if scale >= 0 {
        digits.checked_mul(factor)? == expected
    } else {
        digits == expected.checked_mul(factor)?
    };
    equal.then_some(())
}

#[derive(Deserialize)]
struct RawQdisc<'a> {
    kind: &'a str,
    handle: &'a str,
    parent: Option<&'a str>,
    #[serde(borrow)]
    options: RawQdiscOptions<'a>,
}

#[derive(Deserialize)]
struct RawQdiscOptions<'a> {
    #[serde(borrow)]
    delay: Option<RawDelay<'a>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RawDelay<'a> {
    #[serde(borrow)]
    delay: &'a serde_json::value::RawValue,
    #[serde(borrow)]
    jitter: &'a serde_json::value::RawValue,
    #[serde(borrow)]
    correlation: &'a serde_json::value::RawValue,
}

fn clean_loopback(snapshot: &Value) -> bool {
    snapshot["qdisc"].as_array().is_some_and(|rows| {
        rows.len() == 1 && rows[0]["kind"] == "noqueue" && rows[0]["root"] == true
    }) && snapshot["filters"].as_array().is_some_and(Vec::is_empty)
}

impl ExpectedNetem {
    fn new(snapshot: &Value, ports: &[u16]) -> Result<Self, String> {
        let tick_ns = snapshot["psched"]
            .as_str()
            .and_then(psched_tick_ns)
            .ok_or("unregistered AX42 packet scheduler clock")?;
        let ports: [u16; 3] = ports
            .try_into()
            .map_err(|_| "expected three member ports")?;
        if ports.contains(&0)
            || ports[0] == ports[1]
            || ports[0] == ports[2]
            || ports[1] == ports[2]
        {
            return Err("expected three distinct nonzero member ports".into());
        }
        let delay_ns = (NETEM_DELAY_US * 1000 / tick_ns) * tick_ns;
        Ok(Self {
            tick_ns,
            delay_ns,
            ports,
        })
    }

    fn same_clock(&self, snapshot: &Value) -> bool {
        snapshot["psched"].as_str().and_then(psched_tick_ns) == Some(self.tick_ns)
    }

    fn verified_packets(&self, snapshot: &Value) -> Result<u64, String> {
        if !self.same_clock(snapshot) {
            return Err("packet scheduler clock changed during AX42 trial".into());
        }
        let raw = snapshot["qdisc_json_text"]
            .as_str()
            .ok_or("missing raw tc qdisc JSON")?;
        let parsed: Value = serde_json::from_str(raw).map_err(|_| "invalid raw tc qdisc JSON")?;
        let rows: Vec<RawQdisc<'_>> =
            serde_json::from_str(raw).map_err(|_| "invalid tc qdisc readback")?;
        let root = parsed
            .as_array()
            .and_then(|rows| rows.iter().find(|row| row["handle"] == "1:"));
        let mut shaped = rows
            .iter()
            .filter(|row| row.kind == "netem" && row.handle == "40:");
        let netem = shaped.next().ok_or("missing netem qdisc 40:")?;
        if parsed != snapshot["qdisc"]
            || rows.len() != 2
            || shaped.next().is_some()
            || root.is_none_or(|root| {
                root["root"] != true || root["kind"] != "prio" || root["options"]["bands"] != 4
            })
            || netem.parent != Some("1:4")
        {
            return Err("netem qdisc layout differs from the frozen hook".into());
        }
        let delay = netem
            .options
            .delay
            .as_ref()
            .ok_or("missing netem delay options")?;
        if exact_seconds_ns(delay.delay, self.delay_ns).is_none()
            || exact_seconds_ns(delay.jitter, 0).is_none()
            || exact_seconds_ns(delay.correlation, 0).is_none()
        {
            return Err(
                "netem delay, jitter or correlation differs from the exact AX42 readback".into(),
            );
        }
        let text = snapshot["qdisc_text"]
            .as_str()
            .ok_or("missing tc qdisc text")?;
        let mut netem_lines = text
            .lines()
            .filter_map(|line| line.strip_prefix("qdisc netem 40: "));
        let line = netem_lines.next().ok_or("missing netem 40: in tc text")?;
        let displayed = format!("{}us", self.delay_ns / 1000);
        if netem_lines.next().is_some()
            || !line.starts_with("parent 1:4 ")
            || !line.ends_with(&format!(" delay {displayed}"))
        {
            return Err("netem text does not agree with the exact AX42 JSON readback".into());
        }
        self.verify_filters(snapshot)?;
        netem_packet_count(text)
            .filter(|count| Some(*count) == snapshot["netem_packets"].as_u64())
            .ok_or_else(|| "missing or inconsistent netem packet counter".into())
    }

    fn verify_filters(&self, snapshot: &Value) -> Result<(), String> {
        use std::collections::BTreeSet;

        let expected = self
            .ports
            .into_iter()
            .flat_map(|port| {
                [
                    (u32::from(port) << 16, 0xffff0000),
                    (u32::from(port), 0x0000ffff),
                ]
            })
            .collect::<BTreeSet<_>>();
        let text = snapshot["filter_text"]
            .as_str()
            .ok_or("missing filter snapshot")?;
        let lines = text
            .lines()
            .map(str::trim)
            .filter(|line| line.starts_with("match "))
            .collect::<Vec<_>>();
        let filters = snapshot["filters"]
            .as_array()
            .ok_or("missing structured filters")?;
        let structured = filters
            .iter()
            .filter(|row| !row["options"]["match"].is_null())
            .map(|row| {
                let rule = &row["options"]["match"];
                if row["kind"] != "u32"
                    || row["protocol"] != "ip"
                    || row["pref"] != 1
                    || row["options"]["flowid"] != "1:4"
                    || rule["off"] != 20
                {
                    return None;
                }
                let value = u32::from_str_radix(rule["value"].as_str()?, 16).ok()?;
                let mask = u32::from_str_radix(rule["mask"].as_str()?, 16).ok()?;
                Some((value, mask))
            })
            .collect::<Option<Vec<_>>>();
        let matches = structured.is_some_and(|rules| {
            rules.len() == 6 && rules.into_iter().collect::<BTreeSet<_>>() == expected
        });
        if lines.len() != 6
            || !matches
            || !expected.iter().all(|(value, mask)| {
                lines.contains(&format!("match {value:08x}/{mask:08x} at 20").as_str())
            })
        {
            return Err(
                "active filters do not match both directions of all three member ports".into(),
            );
        }
        Ok(())
    }

    fn verify_growth(&self, initial_packets: u64, active: &Value) -> Result<(), String> {
        if self.verified_packets(active)? <= initial_packets {
            return Err("no confirmed packet passed the private member delay class".into());
        }
        Ok(())
    }
}

fn invoking_hook(hook: &Path, args: &[&str]) -> Result<(), String> {
    let out = Command::new(hook)
        .args(args)
        .output()
        .map_err(|e| e.to_string())?;
    if out.status.success() {
        Ok(())
    } else {
        Err(format!("netem {} failed: {}", args[0], out.status))
    }
}

impl<'a> Netem<'a> {
    pub(super) fn apply(
        network: &'a Network,
        ports: &[u16],
        output: &'a Path,
        fixture: &Path,
    ) -> Result<Self, String> {
        let Network::PrivateNetns {
            netem_hook,
            namespace_inode,
            host_namespace_inode,
        } = network
        else {
            return Ok(Self {
                hook: None,
                output,
                applied: None,
            });
        };
        network.validate(fixture)?;
        let before = tc_snapshot()?;
        write_json(
            &output.join("network-before.json"),
            &json!({
                "before":before, "namespace_inode":namespace_inode, "host_namespace_inode":host_namespace_inode,
                "device":"lo", "ports":ports, "directions":["source","destination"],
                "psched":before["psched"],
                "hook_sha256":crate::sha256_hex(include_bytes!("../../../../scripts/imap/od7-netem.sh")),
                "delay_us_each_way":NETEM_DELAY_US
            }),
        )?;
        if !clean_loopback(&before) {
            return Err("unexpected preexisting qdisc on private loopback".into());
        }
        let expected = ExpectedNetem::new(&before, ports)?;
        let mut guard = Self {
            hook: Some(netem_hook),
            output,
            applied: None,
        };
        let ports = ports
            .iter()
            .map(u16::to_string)
            .collect::<Vec<_>>()
            .join(",");
        invoking_hook(netem_hook, &["apply", &NETEM_DELAY_US.to_string(), &ports])?;
        let active = tc_snapshot()?;
        write_json(&output.join("network-active.json"), &active)?;
        let initial_packets = expected.verified_packets(&active)?;
        guard.applied = Some((expected, initial_packets));
        Ok(guard)
    }

    pub(super) fn finish(mut self, output: &Path) -> Result<(), String> {
        let Some(hook) = self.hook else {
            return Ok(());
        };
        let active = tc_snapshot()?;
        invoking_hook(hook, &["clear"])?;
        self.hook = None;
        let cleared = tc_snapshot()?;
        write_json(
            &output.join("network-after.json"),
            &json!({"active":active, "cleared":cleared}),
        )?;
        let (expected, initial_packets) = self.applied.as_ref().expect("verified netem setup");
        expected.verify_growth(*initial_packets, &active)?;
        if !expected.same_clock(&cleared) || !clean_loopback(&cleared) {
            return Err("private loopback qdisc was not cleared".into());
        }
        Ok(())
    }
}

impl Drop for Netem<'_> {
    fn drop(&mut self) {
        if let Some(hook) = self.hook {
            let active = tc_snapshot();
            let cleared = invoking_hook(hook, &["clear"]);
            let after = tc_snapshot();
            let _ = write_json(
                &self.output.join("network-cleanup.json"),
                &json!({
                    "active":active,"clear_result":cleared,"cleared":after
                }),
            );
        }
    }
}

#[derive(Clone, Copy)]
struct SocketObservation {
    local_port: u16,
    peer_port: u16,
    pid: u32,
    rtt_ms: Option<(f64, f64)>,
}

fn socket_rows(raw: &str) -> Vec<SocketObservation> {
    let mut rows = Vec::new();
    let lines = raw.lines().collect::<Vec<_>>();
    for (index, line) in lines.iter().enumerate() {
        let ports = line
            .split_whitespace()
            .filter_map(|field| field.strip_prefix("127.0.0.1:")?.parse::<u16>().ok())
            .collect::<Vec<_>>();
        let Some(after_pid) = line.split_once("pid=").map(|(_, tail)| tail) else {
            continue;
        };
        let Some(pid) = after_pid
            .split(|c: char| !c.is_ascii_digit())
            .next()
            .and_then(|pid| pid.parse().ok())
        else {
            continue;
        };
        let [local_port, peer_port] = ports.as_slice() else {
            continue;
        };
        let Some(metrics) = lines
            .get(index + 1)
            .filter(|line| line.starts_with(['\t', ' ']))
        else {
            continue;
        };
        let rtt_ms = metrics.split_whitespace().find_map(|field| {
            let (rtt, variation) = field.strip_prefix("rtt:")?.split_once('/')?;
            Some((rtt.parse::<f64>().ok()?, variation.parse::<f64>().ok()?))
        });
        rows.push(SocketObservation {
            local_port: *local_port,
            peer_port: *peer_port,
            pid,
            rtt_ms,
        });
    }
    rows
}

fn member_tcp_rows(raw: &str, members: &[(u32, u16)]) -> Vec<Value> {
    let rows = socket_rows(raw);
    rows.iter().filter_map(|socket| {
        let source_slot = members.iter().position(|&(pid,_)|pid==socket.pid)?;
        let target_slot = members.iter().position(|&(_,port)|port==socket.peer_port)?;
        let target_pid = members[target_slot].0;
        let reciprocal = rows.iter().find(|reciprocal| reciprocal.pid == target_pid
            && reciprocal.local_port == socket.peer_port && reciprocal.peer_port == socket.local_port)?;
        if source_slot==target_slot {
            return None;
        }
        let (rtt, variation) = socket.rtt_ms?;
        if !rtt.is_finite() || !variation.is_finite() || rtt <= 0.0 || variation < 0.0 { return None; }
        Some(json!({
            "source_slot":source_slot,"target_slot":target_slot,"source_pid":socket.pid,"target_pid":target_pid,
            "source_port":socket.local_port,"target_port":socket.peer_port,
            "srtt_us":rtt*1000.0,"rttvar_us":variation*1000.0,
            "reciprocal":{"pid":reciprocal.pid,"local_port":reciprocal.local_port,"peer_port":reciprocal.peer_port}
        }))
    }).collect()
}

pub(super) fn tcp_rtt(members: &[(u32, u16)]) -> Result<Value, String> {
    let before = monotonic_ns();
    let raw = command("ss", &["-Htnip", "state", "established"])?;
    let after = monotonic_ns();
    Ok(json!({
        "read_begin_mono_ns":before,"read_end_mono_ns":after,
        "rows":member_tcp_rows(&raw,members),
        "method":"kernel TCP smoothed RTT over reciprocal loopback sockets of fixture member PIDs"
    }))
}

#[cfg(test)]
#[test]
fn tcp_rtt_ignores_fixture_client_and_unmatched_reciprocal_tuple() {
    let sockets = concat!(
        "0 0 127.0.0.1:50000 127.0.0.1:22010 users:((\"member\",pid=10,fd=7))\n",
        "\t cubic rtt:0.237/0.019 other\n",
        "0 0 127.0.0.1:22010 127.0.0.1:50000 users:((\"member\",pid=11,fd=8))\n",
        "\t cubic rtt:0.051/0.007 other\n",
        "0 0 127.0.0.1:59000 127.0.0.1:22010 users:((\"fixture\",pid=99,fd=9))\n",
        "\t cubic rtt:0.255/0.011 other\n",
        "0 0 127.0.0.1:54000 127.0.0.1:22010 users:((\"member\",pid=10,fd=10))\n",
        "\t cubic rtt:0.237/0.019 other\n",
    );
    let records = member_tcp_rows(sockets, &[(10, 22009), (11, 22010), (12, 22011)]);
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["source_slot"], 0);
    assert_eq!(records[0]["target_slot"], 1);
    assert_eq!(records[0]["srtt_us"], 237.0);
}

#[derive(Clone, Serialize)]
pub(super) struct Process {
    pub pid: u32,
    pub role: &'static str,
    pub slot: Option<usize>,
}

#[derive(Serialize)]
struct Counters {
    user_ticks: u64,
    system_ticks: u64,
    start_ticks: u64,
}

fn counters(path: &Path) -> Result<Counters, String> {
    let value = fs::read_to_string(path).map_err(|e| e.kind().to_string())?;
    let (_, values) = value.rsplit_once(')').ok_or("invalid proc stat")?;
    let fields = values.split_whitespace().collect::<Vec<_>>();
    let field = |idx: usize| {
        fields
            .get(idx)
            .ok_or("missing proc stat field")?
            .parse::<u64>()
            .map_err(|_| "invalid proc stat field")
    };
    Ok(Counters {
        user_ticks: field(11)?,
        system_ticks: field(12)?,
        start_ticks: field(19)?,
    })
}

fn status(path: &Path, key: &str) -> Result<String, String> {
    let body = fs::read_to_string(path).map_err(|e| e.kind().to_string())?;
    body.lines()
        .find_map(|line| line.strip_prefix(key))
        .map(|value| value.trim().to_owned())
        .ok_or_else(|| format!("proc status lacks {key}"))
}

fn threads(root: &Path) -> Result<Vec<Value>, String> {
    let mut tids = fs::read_dir(root)
        .map_err(|e| e.kind().to_string())?
        .filter_map(Result::ok)
        .filter_map(|entry| entry.file_name().to_str()?.parse::<u32>().ok())
        .collect::<Vec<_>>();
    tids.sort_unstable();
    Ok(tids.into_iter().map(|tid| {
        let path = root.join(tid.to_string());
        let before = monotonic_ns();
        let body = fs::read_to_string(path.join("status")).map_err(|e| e.kind().to_string());
        let switch = |key| body.as_ref().map_err(Clone::clone)?.lines()
            .find_map(|line| line.strip_prefix(key)).and_then(|value| value.trim().parse::<u64>().ok())
            .ok_or_else(|| "proc task switch counter absent".to_owned());
        json!({
            "tid":tid, "name":fs::read_to_string(path.join("comm")).map(|name|name.trim().to_owned()).map_err(|e|e.kind().to_string()),
            "counters":counters(&path.join("stat")),
            "affinity":status(&path.join("status"), "Cpus_allowed_list:"),
            "voluntary":switch("voluntary_ctxt_switches:"),
            "involuntary":switch("nonvoluntary_ctxt_switches:"),
            "read_begin_mono_ns":before, "read_end_mono_ns":monotonic_ns()
        })
    }).collect())
}

pub(super) fn resources(processes: &[Process], with_threads: bool) -> Vec<Value> {
    processes
        .iter()
        .map(|process| {
            let dir = PathBuf::from(format!("/proc/{}", process.pid));
            let before = monotonic_ns();
            let usage = counters(&dir.join("stat"));
            let after = monotonic_ns();
            json!({
                "process":process, "usage":usage,
                "read_begin_mono_ns":before, "read_end_mono_ns":after,
                "affinity":with_threads.then(|| status(&dir.join("status"), "Cpus_allowed_list:")),
                "threads":with_threads.then(|| threads(&dir.join("task")))
            })
        })
        .collect()
}

pub(super) fn window_thread_resources(processes: &[Process]) -> Vec<Value> {
    processes
        .iter()
        .map(|process| {
            let root = PathBuf::from(format!("/proc/{}/task", process.pid));
            json!({"process":process, "threads":threads(&root)})
        })
        .collect()
}

#[derive(Debug, Eq, PartialEq, Serialize)]
pub(super) struct GridPlacement {
    slot: usize,
    pid: u32,
    grid_tid: u32,
    grid_start_ticks: u64,
    grid_attested_mono_ns: u64,
}

impl GridPlacement {
    pub(super) fn fixed_identity(&self) -> (u32, u32, u64) {
        (self.pid, self.grid_tid, self.grid_start_ticks)
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct GridAttestation {
    schema_version: u32,
    event: String,
    pid: u32,
    tid: u32,
    start_ticks: u64,
    comm: String,
    observed_monotonic_ns: u64,
}

#[derive(Serialize)]
struct GridTask {
    tid: u32,
    comm: Result<String, String>,
    start_ticks: Result<u64, String>,
    wchan: Result<String, String>,
}

fn grid_tasks(pid: u32) -> Result<Vec<GridTask>, String> {
    let task = PathBuf::from(format!("/proc/{pid}/task"));
    let mut tasks = Vec::new();
    for row in fs::read_dir(task).map_err(|error| error.kind().to_string())? {
        let row = row.map_err(|error| error.kind().to_string())?;
        let tid = row
            .file_name()
            .to_str()
            .and_then(|id| id.parse().ok())
            .ok_or("invalid task entry")?;
        let path = row.path();
        let read = |file| {
            fs::read_to_string(path.join(file))
                .map(|value| value.trim_end().to_owned())
                .map_err(|error| error.kind().to_string())
        };
        tasks.push(GridTask {
            tid,
            comm: read("comm"),
            start_ticks: counters(&path.join("stat")).map(|c| c.start_ticks),
            wchan: read("wchan"),
        });
    }
    tasks.sort_unstable_by_key(|row| row.tid);
    Ok(tasks)
}

fn checked_grid_thread(
    slot: usize,
    pid: u32,
    witness: &GridAttestation,
    tasks: &[GridTask],
    observed_mono_ns: u64,
) -> Result<GridPlacement, &'static str> {
    if witness.schema_version != 1
        || witness.event != "grid_drive_completed"
        || witness.pid != pid
        || witness.tid <= 1
        || witness.start_ticks == 0
        || witness.observed_monotonic_ns == 0
        || witness.observed_monotonic_ns > observed_mono_ns
    {
        return Err("invalid grid drive self-attestation");
    }
    let mut matches = tasks.iter().filter(|task| task.tid == witness.tid);
    let task = matches.next().ok_or("attested grid thread is absent")?;
    if matches.next().is_some() {
        return Err("duplicate attested grid thread ID");
    }
    if task.start_ticks.as_ref().ok() != Some(&witness.start_ticks)
        || task.comm.as_deref().ok() != Some(witness.comm.as_str())
        || witness.comm != "hydracache-grid"
    {
        return Err("live grid thread incarnation differs from self-attestation");
    }
    Ok(GridPlacement {
        slot,
        pid,
        grid_tid: witness.tid,
        grid_start_ticks: witness.start_ticks,
        grid_attested_mono_ns: witness.observed_monotonic_ns,
    })
}

async fn grid_processes(
    cluster: &crate::MemberCluster,
    notes: &Path,
) -> Result<Vec<GridPlacement>, String> {
    let root = cluster
        .spec
        .ax42_read_trace
        .as_ref()
        .ok_or("grid drive witness was not configured")?;
    let paths: [PathBuf; 3] =
        std::array::from_fn(|slot| root.join(format!("member-{slot}/grid-drive-thread.json")));
    let timeout = tokio::time::Instant::now() + Duration::from_secs(3);
    while paths.iter().any(|path| !path.is_file()) && tokio::time::Instant::now() < timeout {
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    let mut evidence = Vec::new();
    let mut placement = Vec::new();
    for (slot, path) in paths.iter().enumerate() {
        let pid = cluster.daemons[slot].0.id();
        let witness = fs::read(path)
            .map_err(|error| error.kind().to_string())
            .and_then(|raw| {
                serde_json::from_slice::<Result<GridAttestation, String>>(&raw)
                    .map_err(|_| "grid drive witness is malformed".to_owned())
            })
            .and_then(std::convert::identity);
        let tasks = grid_tasks(pid);
        let sampled_mono_ns = monotonic_ns();
        let checked = witness
            .as_ref()
            .map_err(String::as_str)
            .and_then(|witness| {
                let tasks = tasks.as_ref().map_err(String::as_str)?;
                checked_grid_thread(slot, pid, witness, tasks, sampled_mono_ns)
            });
        evidence.push(
            json!({"slot":slot,"pid":pid,"witness":witness,"tasks":tasks,
            "sampled_mono_ns":sampled_mono_ns,"selected":checked}),
        );
        placement.extend(checked);
    }
    let distinct = placement
        .iter()
        .map(|row| row.grid_tid)
        .collect::<std::collections::BTreeSet<_>>()
        .len()
        == 3;
    let accepted = placement.len() == 3 && distinct;
    write_json(
        notes,
        &json!({"schema_version":1,"method":"executed_async_grid_drive",
        "harness_pid":std::process::id(),"members":evidence,"accepted":accepted}),
    )?;
    if !accepted {
        return Err(
            "could not validate one self-attested grid drive thread per fixture member".into(),
        );
    }
    Ok(placement)
}

pub(super) async fn coordinate_placement(
    cluster: &crate::MemberCluster,
    request: Option<&Path>,
    ready: Option<&Path>,
    required: bool,
    notes: &Path,
) -> Result<(Value, Vec<GridPlacement>), String> {
    let members = grid_processes(cluster, notes).await?;
    let (Some(request), Some(ready)) = (request, ready) else {
        return if required {
            Err("isolated owner GET needs a placement handshake".into())
        } else {
            Ok((json!(null), members))
        };
    };
    if !validate_absolute(request)
        || !validate_absolute(ready)
        || request.exists()
        || ready.exists()
    {
        return Err("placement uses fresh absolute private control paths".into());
    }
    let proof = json!({"schema_version":1,"harness_pid":std::process::id(),"members":members});
    let raw = serde_json::to_vec(&proof).map_err(|e| e.to_string())?;
    let digest = crate::sha256_hex(&raw);
    let incoming = request.with_extension("incoming");
    let mut file = File::create_new(&incoming).map_err(|e| e.to_string())?;
    file.write_all(&raw).map_err(|e| e.to_string())?;
    drop(file);
    fs::rename(&incoming, request).map_err(|e| e.to_string())?;
    let timeout = tokio::time::Instant::now() + Duration::from_secs(30);
    loop {
        match fs::read(ready) {
            Ok(raw) => {
                let value: Value = serde_json::from_slice(&raw).map_err(|e| e.to_string())?;
                if value["schema_version"] == 1
                    && value["ok"] == true
                    && value["request_sha256"] == digest
                {
                    return Ok((
                        json!({"request":proof,"request_sha256":digest,"accepted":true}),
                        members,
                    ));
                }
                return Err("placement coordinator rejected the fixture roster".into());
            }
            Err(error)
                if error.kind() == std::io::ErrorKind::NotFound
                    && tokio::time::Instant::now() < timeout =>
            {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            Err(_) => {
                return Err("placement coordinator did not produce an accepted receipt".into())
            }
        }
    }
}

#[cfg(test)]
mod grid_placement_tests {
    use super::*;

    fn proof() -> GridAttestation {
        GridAttestation {
            schema_version: 1,
            event: "grid_drive_completed".into(),
            pid: 70,
            tid: 74,
            start_ticks: 250,
            comm: "hydracache-grid".into(),
            observed_monotonic_ns: 300,
        }
    }

    fn task(tid: u32, start_ticks: u64, wchan: &str) -> GridTask {
        GridTask {
            tid,
            comm: Ok("hydracache-grid".into()),
            start_ticks: Ok(start_ticks),
            wchan: Ok(wchan.into()),
        }
    }

    #[test]
    fn grid_placement_uses_the_witness_despite_duplicate_names() {
        let rows = [task(71, 251, "futex_wait"), task(74, 250, "ep_poll")];
        let selected = checked_grid_thread(0, 70, &proof(), &rows, 301).unwrap();
        assert_eq!((selected.grid_tid, selected.grid_start_ticks), (74, 250));
        let rows = [task(74, 250, "0"), task(71, 251, "0")];
        assert_eq!(
            checked_grid_thread(0, 70, &proof(), &rows, 301).unwrap(),
            selected
        );
    }

    #[test]
    fn grid_placement_rejects_duplicate_ids_and_stale_or_missing_identity() {
        assert_eq!(
            checked_grid_thread(
                0,
                70,
                &proof(),
                &[task(74, 250, "0"), task(74, 250, "0")],
                301
            ),
            Err("duplicate attested grid thread ID")
        );
        assert_eq!(
            checked_grid_thread(0, 70, &proof(), &[task(74, 444, "0")], 301),
            Err("live grid thread incarnation differs from self-attestation")
        );
        assert_eq!(
            checked_grid_thread(0, 70, &proof(), &[task(71, 250, "0")], 301),
            Err("attested grid thread is absent")
        );
        for (pid, sampled) in [(71, 301), (70, 299)] {
            assert_eq!(
                checked_grid_thread(0, pid, &proof(), &[task(74, 250, "0")], sampled),
                Err("invalid grid drive self-attestation")
            );
        }
    }
}

pub(super) struct ServerTrace {
    directories: [PathBuf; 3],
    offset: [u64; 3],
    epoch: u64,
    receipts: [Option<TraceReceipt>; 3],
    diagnostic_root: Option<PathBuf>,
}

#[derive(Clone, Copy, Serialize)]
struct TraceReceipt {
    written: u64,
    dropped: u64,
    total_file_bytes: u64,
}

fn trace_receipt(raw: &str, request: &str) -> Option<TraceReceipt> {
    let tail = raw.strip_prefix(request)?.strip_prefix('\t')?;
    let mut fields = tail.split('\t');
    let written = fields.next()?.parse().ok()?;
    let dropped = fields.next()?.parse().ok()?;
    let total_file_bytes = fields.next()?.parse().ok()?;
    fields.next().is_none().then_some(TraceReceipt {
        written,
        dropped,
        total_file_bytes,
    })
}

impl ServerTrace {
    pub(super) fn epoch(&self) -> u64 {
        self.epoch
    }

    pub(super) fn verify_files(&self) -> Result<(), String> {
        for (dir, offset) in self.directories.iter().zip(self.offset) {
            let file = fs::symlink_metadata(dir.join("od7-read-trace.tsv"))
                .map_err(|error| error.to_string())?;
            if !file.is_file() || file.len() != offset {
                return Err("server marker file differs from its closed byte boundary".into());
            }
        }
        Ok(())
    }

    pub(super) fn attach(root: &Path) -> Self {
        Self {
            directories: std::array::from_fn(|slot| root.join(format!("member-{slot}"))),
            offset: [0; 3],
            epoch: 0,
            receipts: [None; 3],
            diagnostic_root: None,
        }
    }

    pub(super) fn create(root: &Path, diagnostic: Option<&Diagnostic>) -> Result<Self, String> {
        let mut trace = Self::attach(root);
        trace.diagnostic_root = diagnostic.map(|diag| diag.root.clone());
        for dir in &trace.directories {
            fs::create_dir(dir).map_err(|error| error.to_string())?;
        }
        Ok(trace)
    }

    pub(super) async fn gate(&mut self, enabled: bool) -> Result<(), String> {
        self.epoch += 1;
        let started = self.diagnostic_root.as_ref().map(|_| monotonic_ns());
        let result = self.request_gate(enabled).await;
        if let (Some(root), Some(started)) = (&self.diagnostic_root, started) {
            write_json(
                &root.join(format!("h4-gate-{:03}.json", self.epoch)),
                &json!({"schema_version":1,"epoch":self.epoch,"enabled":enabled,
                    "request_started_mono_ns":started,"ack_observed_mono_ns":monotonic_ns(),
                    "prior_total_file_bytes":self.offset,"receipts":self.receipts,
                    "issue":result.as_ref().err()}),
            )?;
        }
        result
    }

    async fn request_gate(&mut self, enabled: bool) -> Result<(), String> {
        if self.diagnostic_root.is_some() {
            self.receipts = [None; 3];
        }
        let request = format!("{}\t{}", self.epoch, u8::from(enabled));
        for dir in &self.directories {
            let incoming = dir.join("request.incoming");
            let mut file = File::create_new(&incoming).map_err(|error| error.to_string())?;
            file.write_all(request.as_bytes())
                .map_err(|error| error.to_string())?;
            drop(file);
            fs::rename(incoming, dir.join("request")).map_err(|error| error.to_string())?;
        }
        let timeout = tokio::time::Instant::now() + Duration::from_secs(3);
        loop {
            self.receipts = std::array::from_fn(|slot| {
                let raw = fs::read_to_string(self.directories[slot].join("ack")).ok()?;
                trace_receipt(&raw, &request)
            });
            if self.receipts.iter().all(Option::is_some) {
                if enabled {
                    self.off_receipt()?;
                }
                return Ok(());
            }
            if tokio::time::Instant::now() >= timeout {
                return Err("server marker gate was not acknowledged by every member".into());
            }
            tokio::time::sleep(Duration::from_millis(6)).await;
        }
    }

    pub(super) fn off_receipt(&self) -> Result<Value, String> {
        let unchanged = self
            .receipts
            .iter()
            .zip(self.offset)
            .all(|(receipt, offset)| {
                receipt.is_some_and(|receipt| {
                    receipt.written == 0
                        && receipt.dropped == 0
                        && receipt.total_file_bytes == offset
                })
            });
        if !unchanged {
            return Err("server marker output changed with observation disabled".into());
        }
        Ok(
            json!({"epoch":self.epoch,"unchanged":unchanged,"receipts":self.receipts,
            "expected_total_file_bytes":self.offset}),
        )
    }

    pub(super) fn collect(&mut self) -> Value {
        let mut rows = Vec::new();
        let mut errors = Vec::new();
        for (slot, dir) in self.directories.iter().enumerate() {
            let data = (|| {
                let mut file = File::open(dir.join("od7-read-trace.tsv"))?;
                file.seek(SeekFrom::Start(self.offset[slot]))?;
                let mut data = Vec::new();
                file.read_to_end(&mut data)?;
                Ok::<_, std::io::Error>(data)
            })();
            let data = match data {
                Ok(data) => data,
                Err(error) => {
                    errors.push(json!({"slot":slot,"issue":error.kind().to_string()}));
                    continue;
                }
            };
            self.offset[slot] += data.len() as u64;
            if let Some(receipt) = self.receipts[slot] {
                let parsed = data.iter().filter(|&&byte| byte == b'\n').count() as u64;
                if receipt.dropped != 0
                    || receipt.total_file_bytes != self.offset[slot]
                    || receipt.written != parsed
                {
                    errors.push(json!({"slot":slot,"issue":"server marker boundary, capacity or row count mismatch","raw_rows":parsed}));
                }
            }
            if !data.is_empty() && !data.ends_with(b"\n") {
                errors.push(json!({"slot":slot,"issue":"truncated marker record"}));
            }
            for line in String::from_utf8_lossy(&data).lines() {
                let mut fields = line.split('\t');
                let Some(time) = fields.next().and_then(|value| value.parse::<u64>().ok()) else {
                    continue;
                };
                let Some(kind) = fields.next() else { continue };
                let Some(context) = fields.next().filter(|value| {
                    value.len() == 32 && value.bytes().all(|b| b.is_ascii_hexdigit())
                }) else {
                    continue;
                };
                let payload = fields.collect::<Vec<_>>();
                if matches!(
                    kind,
                    "hc2_dispatch"
                        | "hc2_dispatch_done"
                        | "hc2_reply_grpc_poll"
                        | "hc2_read_quorum"
                        | "owner_read"
                        | "h2_get_read_index_context"
                        | "index_done"
                        | "index_unavailable"
                        | "index_timeout"
                        | "send_started"
                        | "send_finished"
                        | "send_cancelled"
                ) && payload.iter().all(|field| {
                    field
                        .bytes()
                        .all(|value| value.is_ascii_alphanumeric() || matches!(value, b'-' | b'_'))
                }) {
                    rows.push(json!({"slot":slot,"server_mono_ns":time,"event":kind,"context":context,"fields":payload}));
                }
            }
        }
        json!({"scope":"process_relative_monotonic_ns","epoch":self.epoch,"receipts":self.receipts,
            "rows":rows,"errors":errors})
    }
}
