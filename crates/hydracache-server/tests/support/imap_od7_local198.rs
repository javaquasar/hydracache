//! Opt-in §198 local-only, bounded CPU snapshot handshake for unmarked C1.
//! CPU receipts are siblings of the legacy export. They cannot authorize ON.
use super::{hash, local_h6_now, read};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::{self, Read, Write},
    os::{fd::OwnedFd, unix::net::UnixStream},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    time::{Duration, Instant},
};

const SERVER: &str = "ad05b39e312dc47fd9d409c5a5bc3c135c57b8ea0d3eefca9f6744163c27f005";
const MAP: &str = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77";
const PLAN: &str = "42af1c5fc58577e836e3c01d7f2399510669ae553ba6a60fd86a0764449c003f";

fn need(ok: bool, message: &'static str) -> io::Result<()> {
    if ok {
        Ok(())
    } else {
        Err(io::Error::other(message))
    }
}

fn digest_ok(s: &Value) -> bool {
    s.as_str()
        .is_some_and(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_hexdigit()))
}

fn persist(path: &Path, value: &Value) -> io::Result<String> {
    let bytes = serde_json::to_vec(value)?;
    let mut file = File::create_new(path)?;
    file.write_all(&bytes)?;
    file.sync_all()?;
    need(fs::read(path)? == bytes, "journal readback")?;
    Ok(crate::sha256_hex(&bytes))
}

fn exchange(stream: &mut UnixStream, request: &str, limit: Duration) -> io::Result<String> {
    let deadline = Instant::now() + limit;
    let remaining = || {
        deadline
            .checked_duration_since(Instant::now())
            .filter(|t| !t.is_zero())
            .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "CPU deadline"))
    };
    let line = format!("{request}\n");
    let mut pending = line.as_bytes();
    while !pending.is_empty() {
        stream.set_write_timeout(Some(remaining()?))?;
        let sent = stream.write(pending)?;
        need(sent != 0, "CPU helper closed")?;
        pending = &pending[sent..];
    }
    let mut bytes = Vec::new();
    let mut buf = [0; 1024];
    loop {
        stream.set_read_timeout(Some(remaining()?))?;
        let n = stream.read(&mut buf)?;
        remaining()?;
        need(n != 0, "CPU response lost")?;
        bytes.extend_from_slice(&buf[..n]);
        need(bytes.len() <= 16384, "oversized CPU reply")?;
        if let Some(end) = bytes.iter().position(|v| *v == b'\n') {
            need(end + 1 == bytes.len(), "surplus CPU reply")?;
            bytes.pop();
            return String::from_utf8(bytes).map_err(io::Error::other);
        }
    }
}

pub(super) struct Config {
    pub(super) helper: PathBuf,
    pub(super) limits: Value,
    pub(super) timeout: Duration,
}

impl Config {
    pub(super) fn registered(position: &str, fixture: &str, server: &str) -> Option<Self> {
        let path = std::env::var_os("OD7_198_CONFIG");
        let pin = std::env::var_os("OD7_198_CONFIG_SHA256");
        if path.is_none() && pin.is_none() {
            return None;
        }
        assert_eq!(position, "aa");
        let bytes = fs::read(path.expect("CPU configuration")).unwrap();
        assert_eq!(crate::sha256_hex(&bytes), pin.unwrap().to_str().unwrap());
        let config: Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(config["schema_version"], 1);
        assert_eq!(config["fixture_sha256"], fixture);
        assert_eq!(config["server_sha256"], server);
        assert_eq!(server, SERVER);
        let helper = PathBuf::from(config["observer"].as_str().unwrap());
        assert!(helper.is_absolute() && helper.file_name().unwrap() == "observer198.py");
        let dir = helper.parent().unwrap().parent().unwrap();
        for relative in [
            "local198/observer198.py",
            "local197/edges197.py",
            "local197/snapshot197.py",
            "local197/anchors197.py",
        ] {
            assert_eq!(config["sources"][relative], hash(dir.join(relative)));
        }
        assert_eq!(helper, dir.join("local198/observer198.py"));
        let limits = config["limits"].clone();
        for field in ["max_sweep_ns", "max_extra_ns"] {
            assert!(limits[field].as_u64().is_some_and(|n| n > 0));
        }
        let ms = config["timeout_ms"].as_u64().unwrap();
        assert!((1..=30_000).contains(&ms));
        Some(Self {
            helper,
            limits,
            timeout: Duration::from_millis(ms),
        })
    }
}

pub(super) struct Observer {
    root: PathBuf,
    stream: UnixStream,
    child: Child,
    timeout: Duration,
    binding: Value,
    limits: Value,
    events: Vec<Value>,
    index: BTreeMap<String, String>,
    offset: u64,
}

impl Drop for Observer {
    fn drop(&mut self) {
        // EOF asks the helper to retain unflushed observations, even on an unwind.
        let _ = self.stream.shutdown(std::net::Shutdown::Write);
        if !self.events.is_empty() {
            let name = if self.index.is_empty() {
                "init.json".to_string()
            } else {
                format!(
                    "{:03}/controller.json",
                    if self.binding["position"] == loaded200::SERIES {
                        self.index.len() / 2
                    } else if self.binding["position"] == loaded200::POSITION {
                        1
                    } else {
                        self.index.len()
                    }
                )
            };
            let _ = self.record(
                &name,
                Err(io::Error::other(
                    "CPU observation interrupted before publication",
                )),
            );
        }
        let deadline = Instant::now() + Duration::from_millis(500);
        while Instant::now() < deadline {
            match self.child.try_wait() {
                Ok(Some(_)) => return,
                Ok(None) => std::thread::sleep(Duration::from_millis(5)),
                Err(_) => break,
            }
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl Observer {
    pub(super) fn live(
        root: &Path,
        config: Config,
        grid: &Value,
        fixture: &str,
    ) -> io::Result<Self> {
        Self::for_position(root, config, grid, fixture, "aa")
    }

    pub(super) fn for_position(
        root: &Path,
        config: Config,
        grid: &Value,
        fixture: &str,
        position: &str,
    ) -> io::Result<Self> {
        let placement = read(root.join("placement.json"));
        let pid = std::process::id();
        need(
            placement["variant"] == "C"
                && placement["leader"] == 2
                && placement["term"] == 1
                && placement["controller_pid"] == pid
                && placement["registration_sha256"] == grid["registration_sha256"]
                && grid["map_sha256"] == MAP
                && placement["map_sha256"] == MAP,
            "placement mismatch",
        )?;
        let mut roster = json!({"client":{"pid":pid,"start_ticks":placement["controller_start_ticks"],
                          "main_cpu":placement["controller_cpu"],"grid":[]}});
        let members = placement["members"].as_array().unwrap();
        need(members.len() == 3, "member count")?;
        for (slot, m) in members.iter().enumerate() {
            need(
                m["slot"] == slot
                    && m["pid"] == grid["members"][slot]["pid"]
                    && m["connection_generation"] == grid["members"][slot]["connection_generation"],
                "member mismatch",
            )?;
            let group: Vec<_> = m["grid_group"]
                .as_array()
                .unwrap()
                .iter()
                .map(|t| json!({"tid":t["tid"],"start_ticks":t["start_ticks"]}))
                .collect();
            roster[format!("member-{slot}")] = json!({"pid":m["pid"],"start_ticks":m["pid_start_ticks"],
                "main_cpu":placement["controller_cpu"],"grid":group});
        }
        let binding = json!({"kind":"diagnostic","position":position,"index":1,"leader":2,"term":1,
            "registration_sha256":grid["registration_sha256"],"boot_sha256":hash("/proc/sys/kernel/random/boot_id"),
            "fixture_sha256":fixture,"plan_sha256":PLAN,"map_sha256":MAP,"clock":"CLOCK_MONOTONIC",
            "time_namespace":fs::read_link("/proc/self/ns/time")?,"roster":roster});
        Self::start(root, config, binding)
    }

    fn start(root: &Path, config: Config, binding: Value) -> io::Result<Self> {
        let root = root.join("cpu-198");
        fs::create_dir(&root)?;
        let (stream, other) = UnixStream::pair()?;
        let launch = local_h6_now();
        let child = Command::new("python3")
            .args(["-B", "-u"])
            .arg(&config.helper)
            .current_dir(&root)
            .stdin(Stdio::from(OwnedFd::from(other.try_clone()?)))
            .stdout(Stdio::from(OwnedFd::from(other)))
            .spawn()?;
        let mut monitor = Self {
            root,
            child,
            stream,
            timeout: config.timeout,
            binding,
            limits: config.limits,
            events: vec![],
            index: BTreeMap::new(),
            offset: 0,
        };
        let init = json!({"op":"init","index":0,"binding":monitor.binding,"limits":monitor.limits});
        let mut result = monitor.rpc(init);
        if loaded200::timed(&monitor.binding) {
            monitor.events[0]["launch_ns"] = json!(launch);
            result = result.and_then(|_| {
                loaded200::check_response(
                    "init",
                    monitor.events[0]["ack_ns"].as_u64().unwrap() - launch,
                )
            });
        }
        monitor.record("init.json", result)?;
        Ok(monitor)
    }

    fn now(&self) -> u64 {
        local_h6_now() + self.offset
    }

    fn rpc(&mut self, request: Value) -> io::Result<()> {
        let text = request.to_string();
        let sent = self.now();
        let response = exchange(&mut self.stream, &text, self.timeout);
        let ack = self.now();
        self.events
            .push(json!({"request":text,"response":response.as_ref().ok(),
                                 "sent_ns":sent,"ack_ns":ack}));
        let body: Value = serde_json::from_str(&response?)?;
        need(
            body["ok"] == true
                && body["request_sha256"] == crate::sha256_hex(text.as_bytes())
                && digest_ok(&body["sha256"]),
            "missing or foreign CPU confirmation",
        )?;
        let start = body["started_ns"]
            .as_u64()
            .ok_or_else(|| io::Error::other("missing CPU start"))?;
        let end = body["finished_ns"]
            .as_u64()
            .ok_or_else(|| io::Error::other("missing CPU end"))?;
        need(
            sent <= start && start < end && end <= ack,
            "CPU response outside request",
        )?;
        if loaded200::timed(&self.binding) {
            loaded200::check_response(request["op"].as_str().unwrap(), ack - sent)?;
        }
        if request["op"] != "flush" {
            need(
                end - start <= self.limits["max_sweep_ns"].as_u64().unwrap(),
                "CPU sweep too long",
            )?;
        }
        Ok(())
    }

    fn record(&mut self, name: &str, result: io::Result<()>) -> io::Result<()> {
        let value = json!({"schema_version":1,"events":self.events,
                         "error":result.as_ref().err().map(|e|e.to_string())});
        let pin = persist(&self.root.join(name), &value)?;
        self.events.clear();
        result?;
        self.index.insert(name.to_string(), pin);
        Ok(())
    }

    pub(super) fn before(&mut self, i: usize, plan: &str) -> io::Result<()> {
        let series = self.binding["position"] == loaded200::SERIES;
        let expected = if series {
            need(
                (1..=8).contains(&i)
                    && self
                        .index
                        .contains_key(&format!("{i:03}/prepared-controller.json")),
                "missing series preparation",
            )?;
            2 * i
        } else if self.binding["position"] == loaded200::POSITION {
            need(
                i == 1 && self.index.contains_key("prepared-controller.json"),
                "calibration not ready",
            )?;
            2
        } else {
            i
        };
        if !series {
            fs::create_dir(self.root.join(format!("{i:03}")))?;
        }
        let result = need(
            self.index.len() == expected && self.binding["plan_sha256"] == plan,
            "order or plan mismatch",
        )
        .and_then(|_| self.rpc(json!({"op":"before","index":i})));
        if result.is_err() {
            return self.complete(i, result);
        }
        Ok(())
    }

    pub(super) fn after(&mut self, i: usize) -> io::Result<()> {
        self.rpc(json!({"op":"after","index":i}))
    }

    pub(super) fn flush(&mut self, i: usize, mut context: Value) -> io::Result<()> {
        let mut binding = self.binding.clone();
        binding["index"] = json!(i);
        context["binding"] = binding;
        for key in ["max_sweep_ns", "max_extra_ns"] {
            context[key] = self.limits[key].clone();
        }
        self.rpc(json!({"op":"flush","index":i,"context":context}))
    }

    pub(super) fn complete(&mut self, i: usize, result: io::Result<()>) -> io::Result<()> {
        self.record(&format!("{i:03}/controller.json"), result)
    }

    pub(super) fn seal(&self) -> io::Result<String> {
        need(
            self.index.len() == 9 && self.events.is_empty(),
            "incomplete CPU series",
        )?;
        persist(&self.root.join("index.json"), &json!(self.index))
    }
}

/// A lost response must not prevent the original ledger from being published.
pub(super) fn save_and_check(
    save: impl FnOnce(),
    observer: Option<&mut Observer>,
    i: usize,
    post: Option<io::Result<()>>,
    valid: bool,
) -> io::Result<()> {
    save();
    match (observer, post) {
        (None, None) => Ok(()),
        (Some(cpu), Some(result)) => {
            if result.is_err() || !valid {
                return cpu.complete(
                    i,
                    result.and(Err(io::Error::other("phase or trace failed"))),
                );
            }
            Ok(())
        }
        _ => Err(io::Error::other("CPU observation missing")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn local198_deadline_for_partial_response() {
        let (mut client, mut other) = UnixStream::pair().unwrap();
        other.write_all(b"{").unwrap();
        let err = exchange(&mut client, "{}", Duration::from_millis(20)).unwrap_err();
        assert!(matches!(
            err.kind(),
            io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock
        ));
    }

    #[test]
    fn local198_rejects_lost_and_extra_responses() {
        for raw in [&b"no LF"[..], &b"{}\n{}\n"[..]] {
            let (mut client, mut other) = UnixStream::pair().unwrap();
            other.write_all(raw).unwrap();
            other.shutdown(std::net::Shutdown::Write).unwrap();
            assert!(exchange(&mut client, "{}", Duration::from_secs(1)).is_err());
        }
    }

    #[test]
    #[ignore = "explicit offline CPU protocol with synthetic counters, no server"]
    fn local198_offline_protocol() {
        let folder = PathBuf::from(std::env::var_os("OD7_198_OFFLINE").unwrap())
            .canonicalize()
            .unwrap();
        let spec = read(folder.join("input.json"));
        let helper = PathBuf::from(std::env::var_os("OD7_198_SYNTHETIC").unwrap())
            .canonicalize()
            .unwrap();
        assert_eq!(helper.file_name().unwrap(), "synthetic198.py");
        assert_eq!(spec["binding"]["kind"], "synthetic");
        let start = |base: &Path| {
            Observer::start(
                base,
                Config {
                    helper: helper.clone(),
                    limits: spec["limits"].clone(),
                    timeout: Duration::from_secs(5),
                },
                spec["binding"].clone(),
            )
            .unwrap()
        };
        let mut cpu = start(&folder);
        let plan = spec["binding"]["plan_sha256"].as_str().unwrap();
        let init = read(cpu.root.join("init.json"));
        assert_eq!(
            crate::sha256_hex(init["events"][0]["request"].as_str().unwrap().as_bytes()),
            spec["init_sha256"]
        );
        for i in 1..=8 {
            let connected = cpu.now();
            cpu.before(i, plan).unwrap();
            let bridge = cpu.now();
            let start_ns = bridge + 20_000_000;
            cpu.offset += 32_020_000_000;
            let drain = cpu.now();
            let post = cpu.after(i);
            let gate = cpu.now();
            save_and_check(|| {}, Some(&mut cpu), i, Some(post), true).unwrap();
            let mut ctx = spec["counts"][i - 1].clone();
            for (k, v) in [
                ("connected_ns", connected),
                ("bridge_ns", bridge),
                ("start_ns", start_ns),
                ("drain_ns", drain),
                ("gate_ns", gate),
                ("after_ns", cpu.now()),
            ] {
                ctx[k] = json!(v);
            }
            let result = cpu.flush(i, ctx);
            cpu.complete(i, result).unwrap();
        }
        let index = cpu.seal().unwrap();
        persist(
            &folder.join("pins.json"),
            &json!({"index_sha256":index,
              "init_sha256":spec["init_sha256"],"synthetic":true}),
        )
        .unwrap();
        drop(cpu);

        let aborted = folder.join("abort-after");
        fs::create_dir(&aborted).unwrap();
        {
            let mut cpu = start(&aborted);
            cpu.before(1, plan).unwrap();
            cpu.offset += 32_020_000_000;
            let post = cpu.after(1);
            let ledger = aborted.join("phase-model.json");
            save_and_check(
                || {
                    persist(&ledger, &json!({"model":true,"ids":[0,1]})).unwrap();
                },
                Some(&mut cpu),
                1,
                Some(post),
                true,
            )
            .unwrap();
            // The caller returns before flush (e.g. post-phase socket validation failed).
        }
        let journal = read(aborted.join("cpu-198/001/controller.json"));
        assert_eq!(journal["events"].as_array().unwrap().len(), 2);
        assert!(journal["error"].is_string());
        assert!(!aborted.join("cpu-198/index.json").exists());

        // Drop the reply path after the first boundary, then exercise the same publication
        // barrier used by Session::block with a tiny stand-in for the completed ledger.
        let fail = folder.join("lost-after");
        fs::create_dir(&fail).unwrap();
        let mut cpu = start(&fail);
        cpu.before(1, plan).unwrap();
        cpu.stream.shutdown(std::net::Shutdown::Read).unwrap();
        cpu.offset += 32_020_000_000;
        let post = cpu.after(1);
        assert!(post.is_err());
        let ledger = fail.join("phase-model.json");
        let result = save_and_check(
            || {
                persist(&ledger, &json!({"model":true,"ids":[0,1]})).unwrap();
            },
            Some(&mut cpu),
            1,
            Some(post),
            true,
        );
        assert!(result.is_err());
        assert_eq!(read(ledger)["ids"], json!([0, 1]));
        let journal = read(cpu.root.join("001/controller.json"));
        assert!(journal["error"].is_string());
        assert_eq!(journal["events"].as_array().unwrap().len(), 2);
        assert!(cpu.seal().is_err());
        assert!(!cpu.root.join("index.json").exists());
    }
}

#[path = "imap_od7_local199.rs"]
mod idle199;

#[path = "imap_od7_local200.rs"]
pub(super) mod loaded200;
