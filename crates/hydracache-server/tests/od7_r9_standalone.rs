#![cfg(all(target_os = "linux", feature = "od7-r9"))]

//! Six loopback preflight exchanges using the built server and the standalone worker.

use std::{
    fs::{self, File},
    io::{Read, Write},
    net::{Ipv4Addr, TcpListener},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    thread,
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use hydracache_server::od7_rtt::{Member, Registration, DIRECTIONS};
use rcgen::{
    BasicConstraints, CertificateParams, CertifiedIssuer, ExtendedKeyUsagePurpose, IsCa, KeyPair,
};
use rustix::time::{clock_gettime, ClockId};
use serde::Deserialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const BINARY: &str = env!("CARGO_BIN_EXE_hydracache-server");

struct Daemon {
    child: Child,
    log: PathBuf,
}

impl Drop for Daemon {
    fn drop(&mut self) {
        if self.child.try_wait().ok().flatten().is_none() {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

fn wait_for_files(daemons: &mut [Daemon], paths: &[PathBuf; 3]) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while !paths.iter().all(|path| path.is_file()) {
        for daemon in &mut *daemons {
            if let Some(status) = daemon.child.try_wait().unwrap() {
                panic!(
                    "daemon exited before its receipt: {status}\n{}",
                    fs::read_to_string(&daemon.log).unwrap_or_default(),
                );
            }
        }
        assert!(Instant::now() < deadline, "timed out waiting for {paths:?}");
        thread::sleep(Duration::from_millis(10));
    }
}

fn stop_cleanly(daemons: &mut [Daemon]) {
    for daemon in &mut *daemons {
        assert!(daemon.child.try_wait().unwrap().is_none());
        let status = Command::new("kill")
            .arg("-INT")
            .arg(daemon.child.id().to_string())
            .status()
            .unwrap();
        assert!(status.success());
    }
    let deadline = Instant::now() + Duration::from_secs(15);
    for daemon in daemons {
        loop {
            if let Some(status) = daemon.child.try_wait().unwrap() {
                assert!(
                    status.success(),
                    "daemon shutdown failed: {status}\n{}",
                    fs::read_to_string(&daemon.log).unwrap_or_default(),
                );
                break;
            }
            assert!(Instant::now() < deadline, "daemon did not shut down");
            thread::sleep(Duration::from_millis(10));
        }
    }
}

fn executable_hash() -> [u8; 32] {
    let mut file = File::open(BINARY).unwrap();
    let mut hash = Sha256::new();
    let mut bytes = vec![0; 64 * 1024];
    loop {
        let n = file.read(&mut bytes).unwrap();
        if n == 0 {
            return hash.finalize().into();
        }
        hash.update(&bytes[..n]);
    }
}

#[derive(Deserialize)]
struct Ready {
    pid: u32,
    slot: u8,
    registration_sha256: String,
}

#[test]
#[ignore = "explicit local three-daemon R9 preflight, without IMap workload"]
fn standalone_r9_daemon_preflight() {
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    let export = std::env::var_os("OD7_R9_PREFLIGHT_EXPORT").map(PathBuf::from);
    if let Some(path) = &export {
        fs::create_dir(path).unwrap();
    }
    let reservations: [TcpListener; 3] =
        std::array::from_fn(|_| TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap());
    // Each member needs a distinct embedded TLS identity with both EKUs.
    let mut params = CertificateParams::default();
    params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    let ca = CertifiedIssuer::self_signed(params, KeyPair::generate().unwrap()).unwrap();
    fs::write(root.join("ca.pem"), ca.pem()).unwrap();
    fs::write(root.join("token"), "standalone-loopback-fixture-token").unwrap();
    let members = std::array::from_fn(|slot| {
        let address = reservations[slot].local_addr().unwrap();
        let key = KeyPair::generate().unwrap();
        let mut params =
            CertificateParams::new(vec!["localhost".into(), "127.0.0.1".into()]).unwrap();
        params.extended_key_usages = vec![
            ExtendedKeyUsagePurpose::ServerAuth,
            ExtendedKeyUsagePurpose::ClientAuth,
        ];
        let leaf = params.signed_by(&key, &ca).unwrap();
        fs::write(root.join(format!("member-{slot}.pem")), leaf.pem()).unwrap();
        fs::write(root.join(format!("member-{slot}.key")), key.serialize_pem()).unwrap();
        Member {
            node_id: format!("member-127-0-0-1-{}", address.port()),
            generation: 1,
            address,
            tls_name: "localhost".to_owned(),
            leaf_sha256: Sha256::digest(leaf.der()).into(),
        }
    });
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap();
    let now_ms = now.as_millis() as u64;
    let registration = Registration {
        id: format!("standalone-{}-{now_ms}", std::process::id()),
        not_before_unix_ms: now_ms,
        expires_unix_ms: now_ms + 120_000,
        build_sha256: executable_hash(),
        members,
    };
    let registration_bytes = serde_json::to_vec(&registration).unwrap();
    let digest = Sha256::digest(&registration_bytes)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect::<String>();
    if let Some(path) = &export {
        fs::write(path.join("registration.json"), &registration_bytes).unwrap();
    }
    let registration_path = root.join("registration.json");
    fs::write(&registration_path, registration_bytes).unwrap();
    let seeds = registration
        .members
        .iter()
        .map(|member| member.address.to_string())
        .collect::<Vec<_>>()
        .join(",");
    drop(reservations);

    let mut daemons = Vec::new();
    for (slot, member) in registration.members.iter().enumerate() {
        let log = root.join(format!("daemon-{slot}.log"));
        let output = File::create(&log).unwrap();
        let child = Command::new(BINARY)
            .env_clear()
            .env("TOKIO_WORKER_THREADS", "2")
            .env("HYDRACACHE_ROLE", "member")
            .env("HYDRACACHE_CLUSTER_START", "bootstrap")
            .env("HYDRACACHE_CLUSTER_ADDR", member.address.to_string())
            .env(
                "HYDRACACHE_CLUSTER_ADVERTISE_ADDR",
                member.address.to_string(),
            )
            .env("HYDRACACHE_NODE_ID", &member.node_id)
            .env("HYDRACACHE_SEEDS", &seeds)
            .env(
                "HYDRACACHE_STORAGE_DIR",
                root.join(format!("storage-{slot}")),
            )
            .env("HYDRACACHE_ADMIN_API_ENABLED", "false")
            .env("HYDRACACHE_DRAIN_TIMEOUT_MS", "5000")
            .env("HYDRACACHE_TLS_ENABLED", "true")
            .env("HYDRACACHE_TLS_CA_PATH", root.join("ca.pem"))
            .env(
                "HYDRACACHE_TLS_CERT_PATH",
                root.join(format!("member-{slot}.pem")),
            )
            .env(
                "HYDRACACHE_TLS_KEY_PATH",
                root.join(format!("member-{slot}.key")),
            )
            .env("HYDRACACHE_CLUSTER_AUTH_KEY_ID", "r9-standalone-fixture")
            .env("HYDRACACHE_CLUSTER_AUTH_TOKEN_FILE", root.join("token"))
            .env("HYDRACACHE_OD7_RTT_REGISTRATION", &registration_path)
            .env("OD7_R9_DIR", root)
            .env("OD7_R9_SLOT", slot.to_string())
            .stdout(Stdio::from(output.try_clone().unwrap()))
            .stderr(Stdio::from(output))
            .spawn()
            .unwrap();
        daemons.push(Daemon { child, log });
    }
    let results = root.join("results");
    let ready_paths = std::array::from_fn(|slot| results.join(format!("ready-{slot}.json")));
    wait_for_files(&mut daemons, &ready_paths);
    if let Some(path) = &export {
        for src in &ready_paths {
            fs::copy(src, path.join(src.file_name().unwrap())).unwrap();
        }
    }
    let ready =
        ready_paths.map(|path| serde_json::from_slice::<Ready>(&fs::read(path).unwrap()).unwrap());
    for (slot, row) in ready.iter().enumerate() {
        assert_eq!(usize::from(row.slot), slot);
        assert_eq!(row.pid, daemons[slot].child.id());
        assert_eq!(row.registration_sha256, digest);
    }
    let command = tempfile::NamedTempFile::new_in(root).unwrap();
    let clock = clock_gettime(ClockId::Monotonic);
    let start_ns = clock.tv_sec as u64 * 1_000_000_000 + clock.tv_nsec as u64 + 750_000_000;
    serde_json::to_writer(
        command.as_file(),
        &json!({
            "stage": "preflight", "run": 1, "loaded": false,
            "start_ns": start_ns, "registration_sha256": ready[0].registration_sha256,
        }),
    )
    .unwrap();
    command.as_file().flush().unwrap();
    command
        .persist_noclobber(root.join("commands/0.json"))
        .unwrap();
    if let Some(path) = &export {
        fs::copy(root.join("commands/0.json"), path.join("command.json")).unwrap();
    }

    let receipts = std::array::from_fn(|slot| results.join(format!("0-{slot}.json")));
    wait_for_files(&mut daemons, &receipts);
    for (slot, path) in receipts.iter().enumerate() {
        if let Some(out) = &export {
            fs::copy(&path, out.join(format!("receipt-{slot}.json"))).unwrap();
        }
        let receipt: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
        assert_eq!(receipt["pid"], ready[slot].pid);
        assert_eq!(receipt["slot"], slot);
        assert_eq!(receipt["registration_sha256"], digest);
        assert_eq!(receipt["sequence"], 0);
        assert_eq!(receipt["start_ns"], start_ns);
        let series = &receipt["series"];
        assert_eq!(series["stage"], "preflight");
        assert_eq!(series["run"], 1);
        assert_eq!(series["loaded"], false);
        assert_eq!(series["stopped"], Value::Null);
        let samples = series["samples"].as_array().unwrap();
        assert_eq!(samples.len(), 2);
        for (index, sample) in samples.iter().enumerate() {
            let id = slot * 2 + index;
            let (from, to) = DIRECTIONS[id];
            assert_eq!(sample["id"], id);
            assert_eq!(sample["from"], from);
            assert_eq!(sample["to"], to);
            assert_eq!(sample["issue"], Value::Null);
            let request = sample["request"].as_array().unwrap();
            let reply = sample["response"].as_array().unwrap();
            assert_eq!(request.len(), 64);
            assert_eq!(reply.len(), 64);
            assert_eq!(reply[27], 1);
            assert_eq!(&request[..27], &reply[..27]);
            assert_eq!(&request[28..], &reply[28..]);
        }
    }
    assert!(!Path::new(root).join("listeners").exists());
    assert!(!root.join("stop").exists());
    assert_eq!(fs::read_dir(results).unwrap().count(), 6);
    stop_cleanly(&mut daemons);
}
