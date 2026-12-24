//! Observed SDK handshakes and process-owned socket pairs for diagnostic fixtures.

use std::collections::BTreeSet;
use std::fs::{self, File};
use std::io::{self, Write};
use std::net::{Ipv4Addr, SocketAddr};
use std::path::PathBuf;
use std::time::Duration;

use hydracache_client_hc2::{GrpcMtlsAdapter, Hc2Client};
use rustix::time::{clock_gettime, ClockId};
use serde::Serialize;
use serde_json::json;

pub(super) fn monotonic_ns() -> u64 {
    let time = clock_gettime(ClockId::Monotonic);
    time.tv_sec as u64 * 1_000_000_000 + time.tv_nsec as u64
}

pub(super) async fn connect_observed(
    output: &mut File,
    adapter: &GrpcMtlsAdapter,
    slot: usize,
    pid: u32,
    registration_sha256: &str,
    generation: u64,
) -> (Hc2Client, u64) {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(18);
    let mut attempt = 0;
    loop {
        attempt += 1;
        let start_mono_ns = monotonic_ns();
        let result = crate::connect_w10i_once(adapter, "w10i", generation).await;
        let finish_mono_ns = monotonic_ns();
        let error = result.as_ref().err();
        let receipt = json!({
            "registration_sha256": registration_sha256, "slot": slot, "pid": pid,
            "attempt": attempt, "connection_generation": generation,
            "start_mono_ns": start_mono_ns, "finish_mono_ns": finish_mono_ns,
            "accepted": result.is_ok(), "error_code": error.map(|err| format!("{:?}", err.code())),
            "error_detail": error.map(|err| err.safe_detail()),
        });
        // A successful call has already validated the peer handshake generation in the SDK.
        // Append every completed attempt before testing the retry deadline.
        let mut line = serde_json::to_vec(&receipt).unwrap();
        line.push(b'\n');
        output.write_all(&line).expect("append SDK connect receipt");
        match result {
            Ok(client) => return (client, generation),
            Err(error) => assert!(
                tokio::time::Instant::now() < deadline,
                "HC/2 slot {slot} did not connect: {error}",
            ),
        }
        tokio::time::sleep(Duration::from_millis(70)).await;
    }
}

#[derive(Serialize)]
pub(super) struct SocketObservation {
    pub(super) inode: u64,
    pub(super) local: SocketAddr,
    pub(super) remote: SocketAddr,
    pub(super) state: String,
}

pub(super) fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub(super) fn socket_pair<'a>(
    address: SocketAddr,
    servers: &'a [SocketObservation],
    clients: &'a [SocketObservation],
) -> io::Result<(&'a SocketObservation, &'a SocketObservation)> {
    let mut servers = servers
        .iter()
        .filter(|socket| socket.local == address && socket.state == "01");
    let mut clients = clients
        .iter()
        .filter(|socket| socket.remote == address && socket.state == "01");
    let (Some(server), Some(client)) = (servers.next(), clients.next()) else {
        return Err(invalid("HC/2 established socket is missing"));
    };
    if servers.next().is_some()
        || clients.next().is_some()
        || server.remote != client.local
        || server.inode == client.inode
        || server.inode == 0
        || client.inode == 0
    {
        return Err(invalid("requires one matched SDK socket and daemon socket"));
    }
    Ok((server, client))
}

fn proc_address(text: &str) -> Option<SocketAddr> {
    let (host, port) = text.split_once(':')?;
    let host = Ipv4Addr::from(u32::from_str_radix(host, 16).ok()?.to_le_bytes());
    Some(SocketAddr::from((
        host,
        u16::from_str_radix(port, 16).ok()?,
    )))
}

pub(super) fn socket_inodes(process: &std::path::Path) -> io::Result<BTreeSet<u64>> {
    let mut inodes = BTreeSet::new();
    for entry in fs::read_dir(process.join("fd"))? {
        let link = match fs::read_link(entry?.path()) {
            Ok(link) => link,
            // A specific descriptor can close between enumeration and read_link.
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Err(error) => return Err(error),
        };
        if let Some(inode) = link
            .to_str()
            .and_then(|value| value.strip_prefix("socket:["))
            .and_then(|value| value.strip_suffix(']'))
        {
            inodes.insert(
                inode
                    .parse()
                    .map_err(|_| invalid("invalid socket descriptor inode"))?,
            );
        }
    }
    Ok(inodes)
}

pub(super) fn sockets(pid: u32) -> io::Result<Vec<SocketObservation>> {
    let process = PathBuf::from(format!("/proc/{pid}"));
    let inodes = socket_inodes(&process)?;
    let table = fs::read_to_string(process.join("net/tcp"))?;
    Ok(table
        .lines()
        .skip(1)
        .filter_map(|line| {
            let fields: Vec<_> = line.split_whitespace().collect();
            let inode = fields.get(9)?.parse().ok()?;
            let state = *fields.get(3)?;
            (inodes.contains(&inode) && matches!(state, "01" | "0A")).then_some(())?;
            Some(SocketObservation {
                inode,
                local: proc_address(fields[1])?,
                remote: proc_address(fields[2])?,
                state: state.into(),
            })
        })
        .collect())
}

#[cfg(not(feature = "od7-read-trace"))]
mod clean {
    use super::*;
    use std::fs::{DirBuilder, OpenOptions};
    use std::io::Read;
    use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
    use std::path::Path;

    use hydracache_client_hc2::{GrpcMtlsConfig, GrpcQuickAckPolicy};
    use hydracache_server::od7_rtt::Registration;
    use serde::Deserialize;
    use serde_json::Value;
    use sha2::{Digest, Sha256};

    #[derive(Deserialize)]
    struct Roster {
        id: String,
        parent: u32,
        members: [Process; 3],
    }

    #[derive(Deserialize)]
    struct Process {
        slot: usize,
        pid: u32,
        start: u64,
    }

    fn digest(path: &Path) -> String {
        let mut file = File::open(path).expect("open clean E identity source");
        let mut digest = Sha256::new();
        let mut buffer = [0; 65536];
        loop {
            let n = file
                .read(&mut buffer)
                .expect("hash clean E identity source");
            if n == 0 {
                return crate::hex_digest(&digest.finalize());
            }
            digest.update(&buffer[..n]);
        }
    }

    fn process(roster_parent: u32, member: &Process, expected_build: &str) {
        let path = PathBuf::from(format!("/proc/{}", member.pid));
        let stat = fs::read_to_string(path.join("stat")).expect("read member process identity");
        let (_, suffix) = stat.rsplit_once(')').expect("read member stat fields");
        let fields: Vec<_> = suffix.split_whitespace().collect();
        assert_eq!(fields[1].parse::<u32>().unwrap(), roster_parent);
        assert!(member.start > 0);
        assert_eq!(fields[19].parse::<u64>().unwrap(), member.start);
        assert_eq!(digest(&path.join("exe")), expected_build);
    }

    fn snapshot(roster: &Roster, expected_build: &str, generations: &[u64; 3]) -> Vec<Value> {
        let client_sockets = sockets(std::process::id()).expect("read clean E SDK socket table");
        let mut rows = Vec::new();
        for (slot, &port) in [24617, 24618, 24619].iter().enumerate() {
            let member = &roster.members[slot];
            assert_eq!(member.slot, slot);
            process(roster.parent, member, expected_build);
            let address = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
            let server_sockets = sockets(member.pid).expect("read registered member socket table");
            let (server, client) = socket_pair(address, &server_sockets, &client_sockets)
                .expect("one SDK connection and one daemon socket per slot");
            rows.push(json!({
                "slot": slot, "pid": member.pid, "process_start_ticks": member.start,
                "connection_generation": generations[slot], "hc2_addr": address,
                "hc2_connections": 1, "sockets": server_sockets,
                "connection_socket": server, "connection_client_socket": client,
            }));
        }
        rows
    }

    fn publish(directory: &Path, name: &str, value: &Value) {
        let tmp = directory.join("incoming.json");
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)
            .expect("create fresh connect receipt");
        serde_json::to_writer(&file, value).expect("write complete connect receipt");
        file.sync_data().expect("sync connect receipt");
        drop(file);
        fs::hard_link(&tmp, directory.join(name)).expect("publish without replacing receipt");
        fs::remove_file(tmp).expect("remove the staging name");
    }

    // Only the standalone §211 S2 controller supplies this root while its children are alive.
    // No commands, preload, GET or background work originate here.
    #[tokio::test]
    #[ignore = "explicit clean E connection witness against an already prepared loopback S2 group"]
    async fn local214_sdk_connect_receipt() {
        let group = PathBuf::from(std::env::var_os("OD7_214_CONNECT_ROOT").unwrap());
        let output = PathBuf::from(std::env::var_os("OD7_214_CONNECT_OUTPUT").unwrap());
        assert!(group.is_absolute() && output.is_absolute());
        DirBuilder::new()
            .mode(0o700)
            .create(&output)
            .expect("fresh private connection output");
        let registration_raw = fs::read(group.join("registration.json")).unwrap();
        let reg_pin = crate::sha256_hex(&registration_raw);
        assert_eq!(
            reg_pin,
            std::env::var("OD7_214_CONNECT_REGISTRATION_SHA256").unwrap()
        );
        let registration: Registration = serde_json::from_slice(&registration_raw).unwrap();
        assert_eq!(
            crate::sha256_hex(&serde_json::to_vec(&registration).unwrap()),
            reg_pin
        );
        let sdk = digest(Path::new("/proc/self/exe"));
        assert_eq!(sdk, std::env::var("OD7_214_CONNECT_SDK_SHA256").unwrap());
        let expected_build = crate::hex_digest(&registration.build_sha256);
        let boot = digest(Path::new("/proc/sys/kernel/random/boot_id"));
        let machine = digest(Path::new("/etc/machine-id"));
        let roster_raw = fs::read(group.join("s2/roster.json")).unwrap();
        let roster: Roster = serde_json::from_slice(&roster_raw).unwrap();
        assert_eq!(roster.id, registration.id);
        let mut raw = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(output.join("connect-194.jsonl"))
            .expect("publish SDK handshake attempts");
        let mut clients = Vec::new();
        let mut adapters = Vec::new();
        let mut generations = [0; 3];
        let installs = [(18525, 24617), (26211, 24618), (24747, 24619)];
        for (slot, (cluster_port, hc2_port)) in installs.into_iter().enumerate() {
            let member = &roster.members[slot];
            assert_eq!(member.slot, slot);
            assert_eq!(
                registration.members[slot].address,
                SocketAddr::from((Ipv4Addr::LOCALHOST, cluster_port))
            );
            process(roster.parent, member, &expected_build);
            let config = GrpcMtlsConfig::new(
                format!(
                    "https://{}",
                    SocketAddr::from((Ipv4Addr::LOCALHOST, hc2_port))
                ),
                registration.members[slot].tls_name.as_str(),
                fs::read(group.join("ca.pem")).unwrap(),
                fs::read(group.join("client.pem")).unwrap(),
                fs::read(group.join("client.key")).unwrap(),
            )
            .unwrap();
            let adapter = GrpcMtlsAdapter::new(config)
                .with_quickack_policy(GrpcQuickAckPolicy::ValueAndWindowUpdate);
            let (client, accepted) = connect_observed(
                &mut raw,
                &adapter,
                slot,
                member.pid,
                &reg_pin,
                75001 + slot as u64,
            )
            .await;
            clients.push(client);
            adapters.push(adapter);
            generations[slot] = accepted;
        }
        raw.sync_data()
            .expect("sync completed SDK handshake attempts");
        drop(raw);
        let grid = snapshot(&roster, &expected_build, &generations);
        publish(
            &output,
            "connect-grid.json",
            &json!({
                "schema_version": 1, "quickack_variant": "E", "trace_features": [],
                "connect_receipt_source": "sdk_handshake_clean_e",
                "registration_sha256": reg_pin, "build_sha256": expected_build,
                "sdk_executable_sha256": sdk, "boot_id_sha256": boot, "machine_id_sha256": machine,
                "snapshot_mono_ns": monotonic_ns(), "members": grid, "release_eligible": false,
            }),
        );

        let deadline = tokio::time::Instant::now() + Duration::from_secs(8);
        while !output.join("release").try_exists().unwrap() {
            assert!(
                tokio::time::Instant::now() < deadline,
                "missing clean E release marker"
            );
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
        assert_eq!(fs::read(group.join("s2/roster.json")).unwrap(), roster_raw);
        assert_eq!(
            fs::read(group.join("registration.json")).unwrap(),
            registration_raw
        );
        let after = snapshot(&roster, &expected_build, &generations);
        for (before, terminal) in grid.iter().zip(&after) {
            for field in [
                "pid",
                "process_start_ticks",
                "connection_generation",
                "connection_socket",
                "connection_client_socket",
            ] {
                assert_eq!(
                    before[field], terminal[field],
                    "changed clean E socket identity"
                );
            }
        }
        // The handshake uses connect directly. Any application submission invalidates this scope.
        let submitted: Vec<u64> = clients
            .iter()
            .map(|client| client.metrics().submitted)
            .collect();
        publish(
            &output,
            "connect-terminal.json",
            &json!({
                "registration_sha256": reg_pin, "snapshot_mono_ns": monotonic_ns(),
                "members": after, "submitted_by_slot": submitted,
                "issued_gets": 0, "release_eligible": false,
            }),
        );
        for client in &clients {
            client.close();
        }
        drop(clients);
        drop(adapters);
        let client_inodes: BTreeSet<_> = after
            .iter()
            .map(|row| row["connection_client_socket"]["inode"].as_u64().unwrap())
            .collect();
        let mut closed_slots = BTreeSet::new();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        while closed_slots.len() < 3 {
            let current =
                socket_inodes(Path::new("/proc/self")).expect("post-close SDK socket descriptors");
            let sdk_closed = current.is_disjoint(&client_inodes);
            for (slot, member) in roster.members.iter().enumerate() {
                let expected = after[slot]["connection_socket"]["inode"].as_u64().unwrap();
                let server_closed = !socket_inodes(Path::new(&format!("/proc/{}", member.pid)))
                    .expect("post-close member socket descriptors")
                    .contains(&expected);
                if sdk_closed && server_closed {
                    closed_slots.insert(slot);
                }
            }
            if closed_slots.len() < 3 {
                assert!(
                    tokio::time::Instant::now() < deadline,
                    "SDK close was not observed"
                );
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        }
        for member in &roster.members {
            process(roster.parent, member, &expected_build);
        }
        assert_eq!(
            submitted,
            [0, 0, 0],
            "unexpected SDK application submission"
        );
        publish(
            &output,
            "connect-closed.json",
            &json!({
                "registration_sha256": reg_pin, "snapshot_mono_ns": monotonic_ns(),
                "slots": closed_slots, "client_inodes": client_inodes,
                "issued_gets": 0, "release_eligible": false,
            }),
        );
    }
}
