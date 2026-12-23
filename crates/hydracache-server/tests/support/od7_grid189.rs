//! Local §189 cluster with the registered R11 roster and three R9 participants.

use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpListener};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use hydracache_client_hc2::{GrpcMtlsAdapter, GrpcMtlsConfig, GrpcQuickAckPolicy};
use hydracache_server::od7_rtt::{Member, Registration};
use rcgen::{
    BasicConstraints, CertificateParams, CertifiedIssuer, ExtendedKeyUsagePurpose, IsCa, KeyPair,
};
use rustls::pki_types::{pem::PemObject, CertificateDer};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

#[cfg(test)]
use crate::od7_connect214::SocketObservation;
use crate::od7_connect214::{connect_observed, invalid, monotonic_ns, socket_pair, sockets};
use crate::{MemberCluster, MemberClusterSpec, TestPki};

const PORTS: [u16; 12] = [
    18525, 26211, 24747, 24611, 24612, 24613, 24614, 24615, 24616, 24617, 24618, 24619,
];
const LEADER: usize = 2;
const MAP_SHA256: &str = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77";

pub(super) struct PrivateFiles {
    root: PathBuf,
    registration: PathBuf,
    pub(super) token: PathBuf,
    certs: [PathBuf; 3],
    keys: [PathBuf; 3],
}

impl PrivateFiles {
    pub(super) fn configure(&self, command: &mut Command, slot: usize) {
        command
            .env("HYDRACACHE_TLS_CERT_PATH", &self.certs[slot])
            .env("HYDRACACHE_TLS_KEY_PATH", &self.keys[slot])
            .env("HYDRACACHE_OD7_RTT_REGISTRATION", &self.registration)
            .env("OD7_LOCAL_189_DIR", &self.root)
            .env("OD7_LOCAL_189_SLOT", slot.to_string());
    }
}

#[derive(Serialize)]
struct Roster {
    ports: [u16; 12],
    identities: [String; 3],
}

fn private_write(path: &Path, contents: impl AsRef<[u8]>) {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)
        .and_then(|mut file| file.write_all(contents.as_ref()))
        .expect("write fresh §189 private fixture file");
}

pub(crate) fn hash_file(path: &Path) -> [u8; 32] {
    let mut file = File::open(path).expect("open diagnostic evidence or binary");
    let mut hash = Sha256::new();
    let mut buffer = vec![0; 64 * 1024];
    loop {
        let length = file
            .read(&mut buffer)
            .expect("hash diagnostic evidence or binary");
        if length == 0 {
            return hash.finalize().into();
        }
        hash.update(&buffer[..length]);
    }
}

pub(crate) async fn start(root: &Path, pki: &TestPki) -> MemberCluster {
    start_grid(root, pki, None).await
}

pub(crate) async fn start_h6(root: &Path, pki: &TestPki, trace_root: &Path) -> MemberCluster {
    assert_eq!(std::env::var("OD7_LOCAL_SCOPE").as_deref(), Ok("role191"));
    let trace_root = trace_root.canonicalize().expect("existing H6 control root");
    for slot in 0..3 {
        assert!(trace_root.join(format!("member-{slot}")).is_dir());
    }
    start_grid(root, pki, Some(trace_root)).await
}

async fn start_grid(root: &Path, pki: &TestPki, trace_root: Option<PathBuf>) -> MemberCluster {
    let root = root.canonicalize().expect("existing §189 run directory");
    let private = root.join("private");
    DirBuilder::new()
        .mode(0o700)
        .create(&private)
        .expect("fresh §189 private directory");
    let storage = private.join("cluster");
    fs::create_dir(&storage).expect("fresh §189 cluster storage");
    let roster = Roster {
        ports: PORTS,
        identities: std::array::from_fn(|slot| format!("member-127-0-0-1-{}", PORTS[slot])),
    };
    assert_eq!(
        (0..3).min_by_key(|&slot| hydracache::fnv1a64_bytes(roster.identities[slot].as_bytes())),
        Some(LEADER),
    );
    let addresses = PORTS.map(|port| SocketAddr::from((Ipv4Addr::LOCALHOST, port)));
    let mut reservations: Vec<_> = addresses
        .iter()
        .map(|&address| TcpListener::bind(address).expect("reserve the fixed R11 roster"))
        .collect();
    let binary = Path::new(env!("CARGO_BIN_EXE_hydracache-server"));
    let build_sha256 = hash_file(binary);
    let mut ca_params = CertificateParams::default();
    ca_params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    let issuer = CertifiedIssuer::self_signed(ca_params, KeyPair::generate().unwrap()).unwrap();
    let cluster_ca = issuer.pem();
    let ca = private.join("ca.pem");
    private_write(&ca, format!("{cluster_ca}\n{}", pki.ca));
    let files = PrivateFiles {
        root: root.clone(),
        registration: private.join("r9-registration.json"),
        token: private.join("cluster-token"),
        certs: std::array::from_fn(|slot| private.join(format!("member-{slot}.pem"))),
        keys: std::array::from_fn(|slot| private.join(format!("member-{slot}.key"))),
    };
    let mut token_bytes = [0; 32];
    File::open("/dev/urandom")
        .and_then(|mut random| random.read_exact(&mut token_bytes))
        .expect("random fixture-only cluster token");
    private_write(&files.token, crate::hex_digest(&token_bytes));
    let members = std::array::from_fn(|slot| {
        let key = KeyPair::generate().unwrap();
        let mut params =
            CertificateParams::new(vec!["localhost".into(), "127.0.0.1".into()]).unwrap();
        params.extended_key_usages = vec![
            ExtendedKeyUsagePurpose::ServerAuth,
            ExtendedKeyUsagePurpose::ClientAuth,
        ];
        let cert = params.signed_by(&key, &issuer).unwrap();
        private_write(&files.certs[slot], cert.pem());
        private_write(&files.keys[slot], key.serialize_pem());
        Member {
            node_id: roster.identities[slot].clone(),
            generation: 1,
            address: addresses[slot],
            tls_name: "localhost".into(),
            leaf_sha256: Sha256::digest(cert.der()).into(),
        }
    });
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap();
    let now_ms = u64::try_from(now.as_millis()).unwrap();
    let registration = Registration {
        id: format!("local-189-{}-{}", std::process::id(), now.as_nanos()),
        not_before_unix_ms: now_ms,
        expires_unix_ms: now_ms + 15 * 60 * 1000,
        build_sha256,
        members,
    };
    private_write(
        &files.registration,
        serde_json::to_vec_pretty(&registration).unwrap(),
    );
    let client_leaf = CertificateDer::from_pem_slice(pki.client_cert.as_bytes()).unwrap();
    let profile = hydracache_server::DistributedHc2Config {
        tenant: "w10i".into(),
        client_cert_sha256: crate::sha256_hex(client_leaf.as_ref()),
        value_plane: Default::default(),
        chrony: None,
    };
    private_write(
        &storage.join("imap.toml"),
        toml::to_string(&profile).unwrap(),
    );
    let spec = MemberClusterSpec {
        ax42_read_trace: trace_root,
        root: storage,
        addresses,
        names: roster.identities.to_vec(),
        seeds: addresses[..3]
            .iter()
            .map(ToString::to_string)
            .collect::<Vec<_>>()
            .join(","),
        server_cert: files.certs[0].clone(),
        server_key: files.keys[0].clone(),
        ca,
        outbound_faults: [None, None, None],
        drain_timeout_ms: None,
        raft_compaction: false,
        chrony_feed: None,
        lane_matrix: false,
        grid189: Some(files),
    };
    let unused_ports = reservations.drain(3..6).collect();
    let mut connections = spec.ax42_read_trace.as_ref().map(|_| {
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(root.join("connect-194.jsonl"))
            .expect("fresh H6 connection receipt")
    });
    drop(reservations);
    let daemons: Vec<_> = (0..3).map(|slot| spec.spawn(slot)).collect();
    let adapters: Vec<_> = addresses[9..]
        .iter()
        .map(|address| {
            let config = GrpcMtlsConfig::new(
                format!("https://{address}"),
                "localhost",
                cluster_ca.as_bytes(),
                pki.client_cert.as_bytes(),
                pki.client_key.as_bytes(),
            )
            .unwrap();
            GrpcMtlsAdapter::new(config)
                .with_quickack_policy(GrpcQuickAckPolicy::ValueAndWindowUpdate)
        })
        .collect();
    let mut clients = Vec::new();
    let mut generations = Vec::new();
    let registration_sha256 = crate::sha256_hex(&serde_json::to_vec(&registration).unwrap());
    for (slot, adapter) in adapters.iter().enumerate() {
        let generation = 75001 + slot as u64;
        if let Some(output) = &mut connections {
            let (client, accepted) = connect_observed(
                output,
                adapter,
                slot,
                daemons[slot].0.id(),
                &registration_sha256,
                generation,
            )
            .await;
            clients.push(client);
            generations.push(accepted);
        } else {
            clients.push(crate::connect_w10i_generation(adapter, "w10i", generation).await);
        }
    }
    let cluster = MemberCluster {
        spec,
        daemons,
        adapters,
        clients,
        _unused_fixed_ports: unused_ports,
    };
    let http = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    for &address in &addresses[6..9] {
        crate::wait_imap_readiness(&http, address, "ready").await;
    }
    let captured = observe(&root, &http, &cluster, &registration, &roster, &generations).await;
    let staging = private.join("grid.incoming");
    let mut output = File::create_new(&staging).expect("fresh §189 grid observation");
    serde_json::to_writer_pretty(&mut output, &captured).expect("write §189 grid observation");
    output.write_all(b"\n").unwrap();
    drop(output);
    fs::hard_link(&staging, root.join("grid.json")).expect("publish §189 grid observation");
    fs::remove_file(staging).expect("remove §189 grid observation staging file");
    cluster
}

#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
struct Leader {
    node_id: String,
    term: u64,
    epoch: u64,
}

#[derive(Debug, Deserialize, Eq, PartialEq)]
struct ViewMember {
    node_id: String,
    generation: u64,
    role: String,
    reachable: bool,
}

#[derive(Debug, Deserialize, Eq, PartialEq)]
struct Authority {
    source: String,
    leader: Leader,
    members: Vec<ViewMember>,
}

async fn authority(http: &reqwest::Client, address: SocketAddr) -> Authority {
    let mut view: Authority = http
        .get(format!(
            "http://{address}{}",
            crate::ADMIN_CLUSTER_OVERVIEW_PATH
        ))
        .send()
        .await
        .unwrap()
        .error_for_status()
        .unwrap()
        .json()
        .await
        .unwrap();
    view.members
        .sort_by(|left, right| left.node_id.cmp(&right.node_id));
    view
}

#[derive(Serialize)]
struct Owners {
    primary: usize,
    backup: usize,
}

#[derive(Serialize)]
struct MemberPage {
    sequence: u64,
    ages_ms: Vec<u64>,
    primary: Vec<usize>,
    backup: Vec<usize>,
}

async fn owner_pages(http: &reqwest::Client, address: SocketAddr, epoch: u64) -> MemberPage {
    let base = format!("http://{address}{}?limit=64", crate::MANAGEMENT_IMAP_PATH);
    for _ in 0..8 {
        let mut result = MemberPage {
            sequence: 0,
            ages_ms: Vec::new(),
            primary: Vec::new(),
            backup: Vec::new(),
        };
        let mut next = 0;
        loop {
            let url = if next == 0 {
                base.clone()
            } else {
                format!("{base}&after={}&sequence={}", next - 1, result.sequence)
            };
            let response = crate::w10h_admin(http.get(url)).send().await.unwrap();
            if response.status() == reqwest::StatusCode::CONFLICT {
                break;
            }
            let page: Value = response.error_for_status().unwrap().json().await.unwrap();
            assert_eq!(page["schema_version"], 1);
            assert_eq!(page["complete"], true);
            assert_eq!(page["readiness"]["ready"], true);
            assert_eq!(page["readiness"]["epoch"], epoch);
            assert_eq!(page["observation_epoch"], epoch);
            assert_eq!(page["compatible_members"], 3);
            assert_eq!(page["reachable_members"], 3);
            let sequence = page["observation_sequence"].as_u64().unwrap();
            assert!(sequence > 0 && (result.sequence == 0 || sequence == result.sequence));
            result.sequence = sequence;
            let age_ms = page["age_ms"].as_u64().unwrap();
            assert!(age_ms <= 3000, "stale §189 map observation");
            result.ages_ms.push(age_ms);
            let rows = page["partitions"].as_array().unwrap();
            assert!(!rows.is_empty() && rows.len() <= 64);
            for row in rows {
                assert_eq!(row["id"], next);
                if row["local_primary"].as_bool().unwrap() {
                    result.primary.push(next);
                }
                if row["local_backup"].as_bool().unwrap() {
                    result.backup.push(next);
                }
                next += 1;
            }
            let partitions = crate::D2_PARTITION_COUNT.get() as usize;
            if next == partitions {
                assert!(page["next_after"].is_null());
                return result;
            }
            assert!(next < partitions);
            assert_eq!(page["next_after"], next - 1);
        }
    }
    panic!("the §189 map changed during eight pagination attempts");
}

fn owner_slot(pages: &[MemberPage], part: usize, list: impl Fn(&MemberPage) -> &[usize]) -> usize {
    let mut slots = (0..3).filter(|&slot| list(&pages[slot]).binary_search(&part).is_ok());
    let slot = slots.next().expect("missing owner in §189 map");
    assert!(slots.next().is_none(), "duplicate owner in §189 map");
    slot
}

async fn observe(
    root: &Path,
    http: &reqwest::Client,
    cluster: &MemberCluster,
    registration: &Registration,
    roster: &Roster,
    generations: &[u64],
) -> Value {
    let addresses = cluster.spec.addresses;
    let view = authority(http, addresses[6]).await;
    assert_eq!(view.source, "live");
    let diagnostic = std::env::var("OD7_LOCAL_SCOPE").as_deref() == Ok("role191");
    let expected = if diagnostic {
        match std::env::var("OD7_LOCAL_191_LEADER").as_deref() {
            Ok("0") => 0,
            Ok("2") => 2,
            _ => panic!("missing local role"),
        }
    } else {
        LEADER
    };
    let actual = roster
        .identities
        .iter()
        .position(|id| id == &view.leader.node_id)
        .unwrap();
    assert_eq!(actual, expected);
    assert_eq!(view.leader.term, 1, "S2 requires its first election term");
    assert!(view.leader.epoch > 0);
    assert_eq!(view.members.len(), 3);
    for member in &registration.members {
        let observed = view
            .members
            .iter()
            .find(|row| row.node_id == member.node_id)
            .unwrap();
        assert_eq!(observed.generation, member.generation);
        assert_eq!(observed.role, "member");
        assert!(observed.reachable);
    }
    let mut pages = Vec::new();
    for &address in &addresses[6..9] {
        assert_eq!(authority(http, address).await, view);
        pages.push(owner_pages(http, address, view.leader.epoch).await);
    }
    for &address in &addresses[6..9] {
        assert_eq!(authority(http, address).await, view);
    }
    let owners: Vec<_> = (0..crate::D2_PARTITION_COUNT.get() as usize)
        .map(|part| {
            let primary = owner_slot(&pages, part, |page| &page.primary);
            let backup = owner_slot(&pages, part, |page| &page.backup);
            assert_ne!(primary, backup);
            Owners { primary, backup }
        })
        .collect();
    let map = serde_json::to_vec(&("od7-fixed-owners-v1", roster, LEADER, &owners)).unwrap();
    let map_sha256 = crate::sha256_hex(&map);
    assert_eq!(map_sha256, MAP_SHA256, "§189 physical map differs from R11");
    if diagnostic {
        let role_map =
            serde_json::to_vec(&("od7-fixed-owners-v1", roster, actual, &owners)).unwrap();
        let role = json!({"leader_slot":actual,"diagnostic_role_sha256":crate::sha256_hex(&role_map),
            "r11_projection_sha256":map_sha256,"release_eligible":false});
        private_write(&root.join("role.json"), serde_json::to_vec(&role).unwrap());
    }
    let registration_sha256 = crate::sha256_hex(&serde_json::to_vec(registration).unwrap());
    let members: Vec<_> = registration.members.iter().enumerate().map(|(slot, member)| {
        let pid = cluster.daemons[slot].0.id();
        let receipt = root.join("listeners").join(format!("ready-{slot}.json"));
        let listener: Value = serde_json::from_reader(File::open(receipt).unwrap()).unwrap();
        assert_eq!(listener, json!({"pid": pid, "slot": slot, "registration_sha256": registration_sha256}));
        let server_sockets = sockets(pid).expect("read §189 sockets owned by the daemon");
        for &address in &[addresses[slot], addresses[6 + slot], addresses[9 + slot]] {
            assert!(server_sockets.iter().any(|socket| socket.local == address && socket.state == "0A"),
                "slot {slot} does not own listening socket {address}");
        }
        let hc2_connections = server_sockets.iter().filter(|socket| socket.local == addresses[9 + slot] && socket.state == "01").count();
        assert!(hc2_connections > 0, "§189 HC/2 listener has no live connection");
        assert_eq!(cluster.adapters[slot].quickack_policy(), GrpcQuickAckPolicy::ValueAndWindowUpdate);
        let mut member = json!({
            "slot": slot, "node_id": member.node_id, "generation": member.generation, "pid": pid,
            "cluster_addr": member.address, "admin_addr": addresses[6 + slot], "hc2_addr": addresses[9 + slot],
            "tls_name": member.tls_name, "role": "member", "reachable": true,
            "tls_leaf_sha256": crate::hex_digest(&member.leaf_sha256), "sockets": server_sockets,
            "hc2_connections": hc2_connections, "quickack_variant": "E", "owner_page": pages[slot],
            "s2_listener": listener,
        });
        if !generations.is_empty() {
            let client_sockets = sockets(std::process::id()).expect("read SDK sockets at registration");
            let (server, client) = socket_pair(addresses[9 + slot], &server_sockets, &client_sockets)
                .expect("one SDK connection per H6 slot");
            member["connection_generation"] = json!(generations[slot]);
            member["connection_socket"] = json!(server);
            member["connection_client_socket"] = json!(client);
        }
        member
    }).collect();
    json!({
        "schema_version": 1,
        "registration_id": registration.id, "registration_sha256": registration_sha256,
        "build_sha256": crate::hex_digest(&registration.build_sha256),
        "not_before_unix_ms": registration.not_before_unix_ms, "expires_unix_ms": registration.expires_unix_ms,
        "leader_slot": actual, "term": view.leader.term, "epoch": view.leader.epoch, "quorum_ok": true,
        "map_sha256": map_sha256, "roster": roster, "owners": owners, "members": members,
    })
}

#[derive(Deserialize)]
struct GridWitness {
    schema_version: u32,
    event: String,
    pid: u32,
    tid: u32,
    start_ticks: u64,
    comm: String,
    observed_monotonic_ns: u64,
}

fn task_start(stat: &str) -> Option<u64> {
    stat.rsplit_once(')')?
        .1
        .split_whitespace()
        .nth(19)?
        .parse()
        .ok()
}

fn affinity(path: &Path) -> io::Result<String> {
    fs::read_to_string(path.join("status"))?
        .lines()
        .find_map(|line| line.strip_prefix("Cpus_allowed_list:"))
        .map(str::trim)
        .filter(|mask| !mask.is_empty())
        .map(str::to_owned)
        .ok_or_else(|| invalid("missing Linux task affinity"))
}

fn verify_task(
    slot: usize,
    pid: u32,
    at_ns: u64,
    witness: &GridWitness,
    start: Option<u64>,
    comm: &str,
    affinity: &str,
) -> io::Result<()> {
    if witness.schema_version != 1
        || witness.event != "grid_drive_completed"
        || witness.pid != pid
        || witness.tid <= 1
        || witness.observed_monotonic_ns == 0
        || witness.observed_monotonic_ns > at_ns
        || witness.start_ticks == 0
        || Some(witness.start_ticks) != start
        || witness.comm != "hydracache-grid"
        || witness.comm != comm
        || affinity != (slot + 2).to_string()
    {
        return Err(invalid(
            "H6 grid task does not match the live registered placement",
        ));
    }
    Ok(())
}

pub(crate) fn h6_connections(cluster: &MemberCluster) -> io::Result<Value> {
    let files = cluster
        .spec
        .grid189
        .as_ref()
        .ok_or_else(|| invalid("missing local roster"))?;
    let trace_root = cluster
        .spec
        .ax42_read_trace
        .as_ref()
        .ok_or_else(|| invalid("missing local trace"))?;
    let baseline: Value = serde_json::from_reader(File::open(files.root.join("grid.json"))?)?;
    let controller_pid = std::process::id();
    let controller_cpu_list = affinity(Path::new("/proc/self"))?;
    let sdk_sockets = sockets(controller_pid)?;
    let mut observations = Vec::new();
    for (slot, daemon) in cluster.daemons.iter().enumerate() {
        let pid = daemon.0.id();
        let process = PathBuf::from(format!("/proc/{pid}"));
        let daemon_sockets = sockets(pid)?;
        let (server, client) = socket_pair(
            cluster.spec.addresses[9 + slot],
            &daemon_sockets,
            &sdk_sockets,
        )?;
        let registered = &baseline["members"][slot];
        let socket = json!(server);
        let client_socket = json!(client);
        if registered["pid"] != pid
            || registered["connection_socket"] != socket
            || registered["connection_client_socket"] != client_socket
        {
            return Err(invalid("H6 socket identity changed after connect"));
        }
        let witness = trace_root.join(format!("member-{slot}/grid-drive-thread.json"));
        let witness: Result<GridWitness, String> = serde_json::from_reader(File::open(witness)?)?;
        let witness = witness.map_err(invalid_witness)?;
        let task = process.join(format!("task/{}", witness.tid));
        let comm = fs::read_to_string(task.join("comm"))?;
        let ticks = task_start(&fs::read_to_string(task.join("stat"))?);
        let task_affinity = affinity(&task)?;
        let process_cpu_list = affinity(&process)?;
        let sampled_mono_ns = monotonic_ns();
        verify_task(
            slot,
            pid,
            sampled_mono_ns,
            &witness,
            ticks,
            comm.trim_end(),
            &task_affinity,
        )?;
        observations.push(json!({
            "slot": slot, "pid": pid, "controller_pid": controller_pid,
            "sampled_mono_ns": sampled_mono_ns, "process_cpu_list": process_cpu_list,
            "controller_cpu_list": controller_cpu_list, "socket": socket, "client_socket": client_socket,
            "grid_thread": {
                "tid": witness.tid, "start_ticks": witness.start_ticks, "affinity": task_affinity,
                "observed_mono_ns": witness.observed_monotonic_ns,
            },
        }));
    }
    if observations.len() != 3 {
        return Err(invalid("H6 requires snapshots of three slots"));
    }
    Ok(Value::Array(observations))
}

fn invalid_witness(message: String) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub(crate) fn validate_h6_connections(before: &Value, after: &Value) -> io::Result<()> {
    let Some((before, after)) = before.as_array().zip(after.as_array()) else {
        return Err(invalid("H6 snapshots are not arrays"));
    };
    if before.len() != 3 || after.len() != 3 {
        return Err(invalid("H6 snapshots must each have three slots"));
    }
    for (slot, (left, right)) in before.iter().zip(after).enumerate() {
        let keys = [
            "pid",
            "controller_pid",
            "socket",
            "client_socket",
            "process_cpu_list",
            "controller_cpu_list",
            "grid_thread",
        ];
        if left["slot"].as_u64() != Some(slot as u64)
            || left["slot"] != right["slot"]
            || !keys
                .iter()
                .all(|key| !left[*key].is_null() && left[*key] == right[*key])
            || !left["sampled_mono_ns"]
                .as_u64()
                .zip(right["sampled_mono_ns"].as_u64())
                .is_some_and(|(lo, hi)| 0 < lo && lo < hi)
        {
            return Err(invalid(
                "H6 socket or CPU placement changed within the block",
            ));
        }
    }
    Ok(())
}

#[test]
fn local194_grid_exact_socket_pair() {
    let address = SocketAddr::from((Ipv4Addr::LOCALHOST, 42));
    let peer = SocketAddr::from((Ipv4Addr::LOCALHOST, 43));
    let server = SocketObservation {
        inode: 1,
        local: address,
        remote: peer,
        state: "01".into(),
    };
    let client = SocketObservation {
        inode: 2,
        local: peer,
        remote: address,
        state: "01".into(),
    };
    assert!(socket_pair(address, &[], std::slice::from_ref(&client)).is_err());
    assert!(socket_pair(address, std::slice::from_ref(&server), &[]).is_err());
    assert!(socket_pair(
        address,
        std::slice::from_ref(&server),
        std::slice::from_ref(&client)
    )
    .is_ok());
    let wrong = SocketObservation {
        local: address,
        state: client.state.clone(),
        ..client
    };
    assert!(socket_pair(address, std::slice::from_ref(&server), &[wrong]).is_err());
    let duplicate = SocketObservation {
        inode: 999,
        state: server.state.clone(),
        ..server
    };
    assert!(socket_pair(address, &[server, duplicate], &[client]).is_err());
}

#[test]
fn local194_grid_attests_current_task_and_mask() {
    let witness = GridWitness {
        schema_version: 1,
        event: "grid_drive_completed".into(),
        pid: 70,
        tid: 71,
        start_ticks: 102,
        comm: "hydracache-grid".into(),
        observed_monotonic_ns: 240,
    };
    assert!(verify_task(1, 70, 241, &witness, Some(102), "hydracache-grid", "3").is_ok());
    assert!(verify_task(1, 71, 241, &witness, Some(102), "hydracache-grid", "3").is_err());
    assert!(verify_task(1, 70, 239, &witness, Some(102), "hydracache-grid", "3").is_err());
    assert!(verify_task(1, 70, 241, &witness, Some(103), "hydracache-grid", "3").is_err());
    assert!(verify_task(1, 70, 241, &witness, Some(102), "hydracache-grid", "2-4").is_err());
}

#[test]
fn local194_grid_block_rejects_replaced_socket_or_thread() {
    let snapshots = |time| {
        json!((0..3).map(|slot| json!({
        "slot": slot, "pid": 70 + slot, "controller_pid": 90, "sampled_mono_ns": time,
        "process_cpu_list": "0-7", "controller_cpu_list": "0-7",
        "socket": {"inode": 40 + slot}, "client_socket": {"inode": 20 + slot},
        "grid_thread": {"tid": 80 + slot, "start_ticks": 101, "affinity": (2 + slot).to_string()},
    })).collect::<Vec<_>>())
    };
    let before = snapshots(100);
    let after = snapshots(101);
    assert!(validate_h6_connections(&before, &after).is_ok());
    assert!(validate_h6_connections(&before, &before).is_err());
    assert!(validate_h6_connections(&Value::Null, &after).is_err());
    let mut changed = after.clone();
    changed[1]["socket"]["inode"] = json!(999);
    assert!(validate_h6_connections(&before, &changed).is_err());
    changed = after;
    changed[1]["grid_thread"]["start_ticks"] = json!(102);
    assert!(validate_h6_connections(&before, &changed).is_err());
}
