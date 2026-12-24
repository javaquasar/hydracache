//! One disposable E connection per S2 member, held by the V2 owner.

use super::{
    claim_measurement, measurement_plan, parse_pids, require_fixed_profile, require_supervisor,
    run_root, Workload, COMPARISON_ENV,
};
use crate::imap_od7::i5::rv7_receipts::{sdk_snapshot, Receipts};
use crate::od7_connect214::{invalid, monotonic_ns, socket_inodes, socket_pair, sockets};
use crate::od7_grid189::{join_external_connect_only, recheck_external_connect_only};
use serde_json::{json, Value};
use std::ffi::OsStr;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::net::SocketAddr;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::time::{sleep, Instant};

const RELEASE_TIMEOUT: Duration = Duration::from_secs(20);
const CLOSE_TIMEOUT: Duration = Duration::from_secs(2);
const POLL: Duration = Duration::from_millis(20);
const RELEASE: &str = "private/connect-release.json";
const MODE: &str = "OD7_RV7_V3_MODE";
const ADMISSION: &str = "OD7_RV7_V3_ADMISSION";
const ROOT: &str = "OD7_RV7_V3_ROOT";
const PIDS: &str = "OD7_RV7_V3_MEMBER_PIDS";
const DIGEST: &str = "OD7_RV7_V3_REGISTRATION_SHA256";
const ARGS: [&str; 5] = [
    "od7_p3_connect_only",
    "--ignored",
    "--exact",
    "--nocapture",
    "--test-threads=1",
];

fn require_invocation(args: &[std::ffi::OsString], mode: &str, admission: &str) -> io::Result<()> {
    if mode != "connect-only" || admission != "disposable-connect-only" {
        return Err(invalid(
            "requires explicit disposable connect-only admission",
        ));
    }
    if args.len() != ARGS.len()
        || ARGS
            .iter()
            .any(|arg| !args.iter().any(|seen| seen == OsStr::new(arg)))
    {
        return Err(invalid(
            "select only the ignored od7_p3_connect_only test with the exact filter",
        ));
    }
    Ok(())
}

fn require_environment() -> io::Result<()> {
    for (key, _) in std::env::vars_os() {
        let name = key.as_encoded_bytes();
        if (name.starts_with(b"OD7_RV7_V3_")
            && ![MODE, ADMISSION, ROOT, PIDS, DIGEST, COMPARISON_ENV]
                .iter()
                .any(|allowed| key == OsStr::new(allowed)))
            || name.starts_with(b"OD7_R9_")
            || name.starts_with(b"OD7_LOCAL_")
            || name.starts_with(b"HYDRACACHE_OD7_")
            || name == b"HYDRACACHE_RUN_DAEMON_PROCESS_E2E"
        {
            return Err(invalid("unexpected environment for connect-only SDK"));
        }
    }
    Ok(())
}

fn require_member_mode(pids: [u32; 3], mode: &str) -> io::Result<()> {
    let expected = format!("HC_OD7_P3_MODE={mode}");
    for pid in pids {
        let environment = fs::read(format!("/proc/{pid}/environ"))?;
        let mut settings = environment
            .split(|&byte| byte == 0)
            .filter(|value| value.starts_with(b"HC_OD7_P3_MODE="));
        if settings.next() != Some(expected.as_bytes()) || settings.next().is_some() {
            return Err(invalid("live member mode differs from the fixed position"));
        }
    }
    Ok(())
}

fn absent(path: &Path) -> io::Result<bool> {
    match fs::symlink_metadata(path) {
        Ok(_) => Ok(false),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(true),
        Err(error) => Err(error),
    }
}

pub(super) fn require_quiet(root: &Path, ready: bool) -> io::Result<()> {
    if !absent(&root.join("stop"))? || !absent(&root.join("private/s2/stop"))? {
        return Err(invalid("connect-only stopped by the supervisor"));
    }
    for name in ["commands", "i5-native", "results"] {
        let dir = root.join(name);
        if !fs::symlink_metadata(&dir)?.is_dir() {
            return Err(invalid("connect-only requires its prepared directories"));
        }
        let mut count = 0;
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            if name != "results"
                || !entry.file_type()?.is_file()
                || !["ready-0.json", "ready-1.json", "ready-2.json"]
                    .iter()
                    .any(|allowed| entry.file_name() == OsStr::new(allowed))
            {
                return Err(invalid(
                    "unexpected probe or workload evidence during connect-only",
                ));
            }
            count += 1;
        }
        if name == "results" && ready && count != 3 {
            return Err(invalid(
                "connect-only requires readiness from all three members",
            ));
        }
    }
    Ok(())
}

fn released(path: &Path, expected: &Value) -> io::Result<bool> {
    if absent(path)? {
        return Ok(false);
    }
    if !fs::symlink_metadata(path)?.is_file() {
        return Err(invalid("connect-only release must be a regular file"));
    }
    let mut raw = Vec::new();
    File::open(path)?.take(1025).read_to_end(&mut raw)?;
    if raw.len() > 1024 || serde_json::from_slice::<Value>(&raw)? != *expected {
        return Err(invalid("connect-only release has a different identity"));
    }
    Ok(true)
}

fn require_unexpired(grid: &Value) -> io::Result<()> {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(io::Error::other)?;
    if grid["expires_unix_ms"]
        .as_u64()
        .is_none_or(|expiry| now.as_millis() >= u128::from(expiry))
    {
        return Err(invalid("connect-only registration expired"));
    }
    Ok(())
}

fn require_empty_sdk(sdk: &[Value]) -> io::Result<()> {
    let empty = json!({"submitted": 0, "completed": 0, "failed": 0, "cancelled": 0, "late": 0, "pending": 0});
    if sdk.len() != 3 || sdk.iter().any(|slot| *slot != empty) {
        return Err(invalid(
            "unexpected SDK application traffic during connect-only",
        ));
    }
    Ok(())
}

fn live_inodes(grid: &Value, pids: [u32; 3]) -> io::Result<([u64; 3], [u64; 3])> {
    let client_sockets = sockets(std::process::id())?;
    let mut client_inodes = [0; 3];
    let mut server_inodes = [0; 3];
    for (slot, pid) in pids.into_iter().enumerate() {
        let member = &grid["members"][slot];
        let address: SocketAddr = serde_json::from_value(member["hc2_addr"].clone())?;
        let server_sockets = sockets(pid)?;
        let (server, client) = socket_pair(address, &server_sockets, &client_sockets)?;
        if member["pid"] != pid
            || member["connection_socket"] != json!(server)
            || member["connection_client_socket"] != json!(client)
        {
            return Err(invalid(
                "connect-only socket identity changed before release",
            ));
        }
        client_inodes[slot] = client.inode;
        server_inodes[slot] = server.inode;
    }
    Ok((client_inodes, server_inodes))
}

async fn observe_close(
    pids: [u32; 3],
    client_inodes: [u64; 3],
    server_inodes: [u64; 3],
) -> io::Result<()> {
    let deadline = Instant::now() + CLOSE_TIMEOUT;
    loop {
        let local = socket_inodes(Path::new("/proc/self"))?;
        let mut closed = client_inodes.iter().all(|inode| !local.contains(inode));
        for (pid, inode) in pids.into_iter().zip(server_inodes) {
            closed &= !socket_inodes(Path::new(&format!("/proc/{pid}")))?.contains(&inode);
        }
        if closed {
            return Ok(());
        }
        if Instant::now() >= deadline {
            return Err(invalid("connect-only socket close was not observed"));
        }
        sleep(POLL).await;
    }
}

fn publish_close(root: &Path, receipt: &Value) -> io::Result<()> {
    let staging = root.join("private/connection-close.incoming");
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&staging)?;
    serde_json::to_writer(&mut file, receipt)?;
    file.write_all(b"\n")?;
    file.sync_data()?;
    drop(file);
    fs::hard_link(&staging, root.join("connection-close.json"))?;
    fs::remove_file(staging)
}

pub(crate) async fn run() -> io::Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    require_invocation(
        &args,
        &std::env::var(MODE).unwrap_or_default(),
        &std::env::var(ADMISSION).unwrap_or_default(),
    )?;
    require_environment()?;
    let root = run_root()?;
    require_supervisor(&root)?;
    let required = |key| std::env::var(key).map_err(io::Error::other);
    let pids = parse_pids(&required(PIDS)?)?;
    let digest = required(DIGEST)?;
    let mode = required(COMPARISON_ENV)?;
    let plan = measurement_plan(&root, &digest)?;
    let Workload::Fixed { run_id, .. } =
        require_fixed_profile(&root.join("comparison.json"), &mode, &plan)?
    else {
        return Err(invalid("connect-only requires a fixed comparison position"));
    };
    let release_path = root.join(RELEASE);
    if !absent(&release_path)? {
        return Err(invalid(
            "connect-only release must follow the live identity",
        ));
    }
    require_quiet(&root, false)?;
    require_member_mode(pids, &mode)?;
    claim_measurement(&root)?;

    let (members, grid) = join_external_connect_only(&root, pids, &digest).await?;
    require_empty_sdk(&sdk_snapshot(&members.clients))?;
    require_quiet(&root, true)?;
    require_unexpired(&grid)?;
    if !absent(&release_path)? {
        return Err(invalid(
            "connect-only release must follow the live identity",
        ));
    }
    let receipts = Receipts::connect(
        &root.join("private/v2.sock"),
        &run_id,
        &digest,
        pids,
        &members.clients,
    )?;
    let deadline = Instant::now() + RELEASE_TIMEOUT;
    let expected = json!({"run_id": run_id, "registration_sha256": digest});
    loop {
        receipts.check().map_err(io::Error::other)?;
        require_quiet(&root, true)?;
        require_unexpired(&grid)?;
        if Instant::now() >= deadline {
            return Err(invalid("missing connect-only release"));
        }
        if released(&release_path, &expected)? {
            break;
        }
        sleep(POLL).await;
    }

    let released_mono_ns = monotonic_ns();
    let (client_inodes, server_inodes) = live_inodes(&grid, pids)?;
    for client in &members.clients {
        client.close();
    }
    observe_close(pids, client_inodes, server_inodes).await?;
    let closed_mono_ns = monotonic_ns();
    let sdk = sdk_snapshot(&members.clients);
    require_empty_sdk(&sdk)?;
    recheck_external_connect_only(&root, pids, &digest, &grid).await?;
    require_quiet(&root, true)?;
    require_unexpired(&grid)?;
    receipts.check().map_err(io::Error::other)?;
    publish_close(
        &root,
        &json!({
            "schema_version": 1, "run_id": run_id, "registration_sha256": digest, "mode": mode,
            "member_pids": pids, "opened_mono_ns": grid["opened_mono_ns"], "released_mono_ns": released_mono_ns,
            "closed_mono_ns": closed_mono_ns, "closed_slots": [0, 1, 2],
            "client_inodes": client_inodes, "server_inodes": server_inodes, "sdk": sdk,
            "issued_gets": 0, "issued_r9": 0, "release_eligible": false,
        }),
    )?;
    receipts.finish(&members.clients).map_err(io::Error::other)
}

#[test]
fn connect_only_checks_registration_expiry() {
    assert!(require_unexpired(&json!({})).is_err());
    assert!(require_unexpired(&json!({"expires_unix_ms": 0})).is_err());
    assert!(require_unexpired(&json!({"expires_unix_ms": u64::MAX})).is_ok());
}

#[test]
fn connect_only_requires_its_exact_selection_and_admission() {
    let mut args: Vec<_> = ARGS.map(Into::into).into();
    assert!(require_invocation(&args, "connect-only", "disposable-connect-only").is_ok());
    assert!(require_invocation(&args, "measure", "disposable-connect-only").is_err());
    assert!(require_invocation(&args, "connect-only", "disposable-first-read").is_err());
    args.pop();
    assert!(require_invocation(&args, "connect-only", "disposable-connect-only").is_err());
}

#[test]
fn connect_only_refuses_r9_commands_and_a_foreign_release() {
    let output = tempfile::tempdir().unwrap();
    let root = output.path();
    for name in ["private", "private/s2", "commands", "results", "i5-native"] {
        fs::create_dir(root.join(name)).unwrap();
    }
    for slot in 0..3 {
        File::create(root.join(format!("results/ready-{slot}.json"))).unwrap();
    }
    assert!(require_quiet(root, true).is_ok());
    File::create(root.join("commands/0.json")).unwrap();
    assert!(require_quiet(root, true).is_err());

    let path = root.join(RELEASE);
    let expected = json!({"run_id": "id", "registration_sha256": "digest"});
    assert!(!released(&path, &expected).unwrap());
    fs::write(
        &path,
        br#"{"run_id":"foreign","registration_sha256":"digest"}"#,
    )
    .unwrap();
    assert!(released(&path, &expected).is_err());
    fs::write(&path, serde_json::to_vec(&expected).unwrap()).unwrap();
    assert!(released(&path, &expected).unwrap());
}
