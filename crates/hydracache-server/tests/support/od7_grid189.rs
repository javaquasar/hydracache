//! Local §189 cluster with the registered R11 roster and three R9 participants.

use std::collections::BTreeMap;
use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpListener};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use hydracache_client_hc2::{GrpcMtlsAdapter, GrpcMtlsConfig, GrpcQuickAckPolicy, Hc2Client};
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
    s2_id: Option<String>,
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
            .env("HYDRACACHE_OD7_RTT_REGISTRATION", &self.registration);
        if let Some(id) = &self.s2_id {
            // The supervisor supplies HC_OD7_S2_PARENT when it starts the members.
            command
                .env("HC_OD7_S2_DIR", self.root.join("private/s2"))
                .env("HC_OD7_S2_ID", id)
                .env("HC_OD7_S2_SLOT", slot.to_string())
                .env("OD7_R9_DIR", &self.root)
                .env("OD7_R9_SLOT", slot.to_string());
        } else {
            command
                .env("OD7_LOCAL_189_DIR", &self.root)
                .env("OD7_LOCAL_189_SLOT", slot.to_string());
        }
    }
}

#[derive(Serialize)]
struct Roster {
    ports: [u16; 12],
    identities: [String; 3],
}

impl Roster {
    fn fixed() -> Self {
        let identities = std::array::from_fn(|slot| format!("member-127-0-0-1-{}", PORTS[slot]));
        assert_eq!(
            (0..3).min_by_key(|&slot| hydracache::fnv1a64_bytes(identities[slot].as_bytes())),
            Some(LEADER),
        );
        Self {
            ports: PORTS,
            identities,
        }
    }

    fn addresses(&self) -> [SocketAddr; 12] {
        self.ports
            .map(|port| SocketAddr::from((Ipv4Addr::LOCALHOST, port)))
    }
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
    let storage = fresh_storage(&root);
    let roster = Roster::fixed();
    let addresses = roster.addresses();
    let mut reservations: Vec<_> = addresses
        .iter()
        .map(|&address| TcpListener::bind(address).expect("reserve the fixed R11 roster"))
        .collect();
    let binary = Path::new(env!("CARGO_BIN_EXE_hydracache-server"));
    let (spec, registration, cluster_ca) =
        prepare_grid(&root, storage, pki, &roster, binary, trace_root, None);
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
    let adapters = adapters(&addresses, &cluster_ca, &pki.client_cert, &pki.client_key);
    let mut clients = Vec::new();
    let mut generations = Vec::new();
    let registration_sha256 = registration_digest(&registration);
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
    let http = ready_http(&addresses).await;
    let pids = std::array::from_fn(|slot| daemons[slot].0.id());
    let diagnostic = std::env::var("OD7_LOCAL_SCOPE").as_deref() == Ok("role191");
    let captured = observe(
        &root,
        &http,
        &registration,
        &roster,
        GridConnections {
            adapters: &adapters,
            pids,
            generations: &generations,
        },
        diagnostic,
        false,
    )
    .await;
    publish_grid(&root, &captured);
    MemberCluster {
        spec,
        daemons,
        adapters,
        clients,
        _unused_fixed_ports: unused_ports,
    }
}

fn fresh_storage(root: &Path) -> PathBuf {
    let private = root.join("private");
    DirBuilder::new()
        .mode(0o700)
        .create(&private)
        .expect("fresh §189 private directory");
    let storage = private.join("cluster");
    fs::create_dir(&storage).expect("fresh §189 cluster storage");
    storage
}

fn prepare_grid(
    root: &Path,
    storage: PathBuf,
    pki: &TestPki,
    roster: &Roster,
    binary: &Path,
    trace_root: Option<PathBuf>,
    s2_id: Option<String>,
) -> (MemberClusterSpec, Registration, String) {
    let private = root.join("private");
    let addresses = roster.addresses();
    let build_sha256 = hash_file(binary);
    let mut ca_params = CertificateParams::default();
    ca_params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    let issuer = CertifiedIssuer::self_signed(ca_params, KeyPair::generate().unwrap()).unwrap();
    let cluster_ca = issuer.pem();
    let ca = private.join("ca.pem");
    private_write(&ca, format!("{cluster_ca}\n{}", pki.ca));
    let files = PrivateFiles {
        root: root.to_owned(),
        s2_id,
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
        id: files
            .s2_id
            .clone()
            .unwrap_or_else(|| format!("local-189-{}-{}", std::process::id(), now.as_nanos())),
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
        m3_epoch_trace: None,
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
    (spec, registration, cluster_ca)
}

fn adapters(addresses: &[SocketAddr; 12], ca: &str, cert: &str, key: &str) -> Vec<GrpcMtlsAdapter> {
    addresses[9..]
        .iter()
        .map(|address| {
            let config = GrpcMtlsConfig::new(
                format!("https://{address}"),
                "localhost",
                ca.as_bytes(),
                cert.as_bytes(),
                key.as_bytes(),
            )
            .unwrap();
            GrpcMtlsAdapter::new(config)
                .with_quickack_policy(GrpcQuickAckPolicy::ValueAndWindowUpdate)
        })
        .collect()
}

fn registration_digest(registration: &Registration) -> String {
    crate::sha256_hex(&serde_json::to_vec(registration).unwrap())
}

async fn ready_http(addresses: &[SocketAddr; 12]) -> reqwest::Client {
    let http = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    for &address in &addresses[6..9] {
        crate::wait_imap_readiness(&http, address, "ready").await;
    }
    http
}

fn publish_grid(root: &Path, captured: &Value) {
    let staging = root.join("private/grid.incoming");
    let mut output = File::create_new(&staging).expect("fresh §189 grid observation");
    serde_json::to_writer_pretty(&mut output, captured).expect("write §189 grid observation");
    output.write_all(b"\n").unwrap();
    drop(output);
    fs::hard_link(&staging, root.join("grid.json")).expect("publish §189 grid observation");
    fs::remove_file(staging).expect("remove §189 grid observation staging file");
}

#[derive(Serialize)]
struct MemberCommand {
    argv: Vec<String>,
    env: BTreeMap<String, String>,
    env_remove: Vec<String>,
    log: PathBuf,
}

impl MemberCommand {
    fn prepare(spec: &MemberClusterSpec, slot: usize, binary: &Path) -> Self {
        let command = spec.member_command(slot, true, binary, "bootstrap");
        let argv = std::iter::once(command.get_program())
            .chain(command.get_args())
            .map(|part| part.to_str().expect("UTF-8 member command").to_owned())
            .collect();
        let mut env = BTreeMap::new();
        let mut env_remove = Vec::new();
        for (key, value) in command.get_envs() {
            let key = key
                .to_str()
                .expect("UTF-8 member environment name")
                .to_owned();
            if let Some(value) = value {
                env.insert(
                    key,
                    value
                        .to_str()
                        .expect("UTF-8 member environment value")
                        .to_owned(),
                );
            } else {
                env_remove.push(key);
            }
        }
        Self {
            argv,
            env,
            env_remove,
            log: spec.root.join(format!("member-{slot}.log")),
        }
    }
}

pub(super) fn prepare_external(root: &Path, binary: &Path, measurer: &Path) {
    let storage = fresh_storage(root);
    for name in ["commands", "results", "i5-native", "private/s2"] {
        DirBuilder::new()
            .mode(0o700)
            .create(root.join(name))
            .expect("fresh V3 directory");
    }
    let pki = crate::pki();
    let roster = Roster::fixed();
    let mut group = [0; 16];
    File::open("/dev/urandom")
        .and_then(|mut source| source.read_exact(&mut group))
        .expect("random V3 startup identity");
    let s2_id = crate::hex_digest(&group);
    let (spec, registration, cluster_ca) = prepare_grid(
        root,
        storage,
        &pki,
        &roster,
        binary,
        None,
        Some(s2_id.clone()),
    );
    let private = root.join("private");
    private_write(&private.join("cluster-ca.pem"), cluster_ca);
    private_write(&private.join("client.pem"), pki.client_cert);
    private_write(&private.join("client.key"), pki.client_key);
    let member_commands: [_; 3] =
        std::array::from_fn(|slot| MemberCommand::prepare(&spec, slot, binary));
    let plan = json!({
        "schema_version": 1,
        "run_id": registration.id,
        "s2_id": s2_id,
        "registration_sha256": registration_digest(&registration),
        "member_binary_sha256": crate::hex_digest(&registration.build_sha256),
        "measurement_binary": measurer,
        "measurement_binary_sha256": crate::hex_digest(&hash_file(measurer)),
        "member_commands": member_commands,
    });
    let staging = private.join("member-plan.incoming");
    private_write(&staging, serde_json::to_vec_pretty(&plan).unwrap());
    fs::hard_link(&staging, private.join("member-plan.json"))
        .expect("publish fresh V3 member plan");
    fs::remove_file(staging).expect("remove V3 member plan staging file");
}

#[test]
fn v3_external_plan_prepares_three_commands_without_running_the_binary() {
    use std::os::unix::fs::PermissionsExt;

    let temp = tempfile::tempdir().unwrap();
    let binary = temp.path().join("not-an-executable");
    fs::write(&binary, b"V3 plan test").unwrap();
    let root = temp.path().join("run");
    fs::create_dir(&root).unwrap();
    prepare_external(&root, &binary, &binary);
    let plan_path = root.join("private/member-plan.json");
    let plan = read_receipt(&plan_path).unwrap();
    assert_eq!(
        fs::metadata(plan_path).unwrap().permissions().mode() & 0o777,
        0o600
    );
    assert_eq!(plan["schema_version"], 1);
    assert_eq!(
        plan["member_binary_sha256"],
        crate::hex_digest(&hash_file(&binary))
    );
    let commands = plan["member_commands"].as_array().unwrap();
    assert_eq!(commands.len(), 3);
    let registration: Registration =
        serde_json::from_reader(File::open(root.join("private/r9-registration.json")).unwrap())
            .unwrap();
    let digest = plan["registration_sha256"].as_str().unwrap();
    let roster = Roster::fixed();
    validate_external_registration(&registration, digest, &roster).unwrap();
    assert!(validate_external_registration(&registration, &"0".repeat(64), &roster).is_err());
    for (slot, command) in commands.iter().enumerate() {
        let env = command["env"].as_object().unwrap();
        assert_eq!(command["argv"], json!([binary]));
        assert_eq!(command["env_remove"], json!([]));
        assert_eq!(env["HYDRACACHE_NODE_ID"], roster.identities[slot]);
        assert_eq!(env["HYDRACACHE_CLUSTER_START"], "bootstrap");
        assert_eq!(env["HC_OD7_S2_ID"], plan["s2_id"]);
        assert_eq!(env["HC_OD7_S2_SLOT"], slot.to_string());
        assert_eq!(env["HC_OD7_S2_DIR"], json!(root.join("private/s2")));
        assert_eq!(env["OD7_R9_SLOT"], slot.to_string());
        assert_eq!(env["OD7_R9_DIR"], json!(root));
        assert!(!env.contains_key("OD7_LOCAL_189_SLOT"));
        assert!(!env.contains_key("HC_OD7_S2_PARENT"));
        assert!(!env.contains_key("HYDRACACHE_OD7_READ_TRACE"));
        assert!(!Path::new(command["log"].as_str().unwrap()).exists());
    }
    assert!(!root.join("listeners").exists());
    assert!(!root.join("private/s2/roster.json").exists());
    assert!(!root.join("grid.json").exists());
}

/// A client-side view of a group whose processes remain under independent supervision.
pub(crate) struct ExternalMembers {
    pub(crate) clients: Vec<Hc2Client>,
    pub(crate) admin_addresses: [SocketAddr; 3],
    pub(crate) names: Vec<String>,
    pub(crate) member_pids: [u32; 3],
}

fn validate_external_registration(
    registration: &Registration,
    digest: &str,
    roster: &Roster,
) -> io::Result<()> {
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis();
    let addresses = roster.addresses();
    if registration_digest(registration) != digest
        || now < u128::from(registration.not_before_unix_ms)
        || now >= u128::from(registration.expires_unix_ms)
        || !registration
            .members
            .iter()
            .enumerate()
            .all(|(slot, member)| {
                member.node_id == roster.identities[slot]
                    && member.address == addresses[slot]
                    && member.generation == 1
                    && member.tls_name == "localhost"
            })
    {
        return Err(invalid(
            "V3 registration does not match the admitted R11 roster",
        ));
    }
    Ok(())
}

fn member_identity(slot: usize, pid: u32, digest: &str) -> Value {
    json!({"pid": pid, "slot": slot, "registration_sha256": digest})
}

fn read_receipt(path: &Path) -> io::Result<Value> {
    Ok(serde_json::from_reader(File::open(path)?)?)
}

fn process_parent(stat: &str) -> Option<u32> {
    stat.rsplit_once(')')?
        .1
        .split_whitespace()
        .nth(1)?
        .parse()
        .ok()
}

fn verify_native_s2_marks(control: &Path, slot: usize, expected: &Value) -> io::Result<()> {
    for label in ["ready", "release-tick", "release-campaign"] {
        let path = control.join(format!("{label}-{slot}.json"));
        if label == "release-campaign" && slot != LEADER {
            if path.try_exists()? {
                return Err(invalid("V3 S2 recorded an unexpected campaign slot"));
            }
        } else if read_receipt(&path)? != *expected {
            return Err(invalid(
                "V3 native S2 startup mark does not match the live member",
            ));
        }
    }
    Ok(())
}

#[test]
fn v3_native_s2_marks_require_the_matching_campaign_release() {
    let files = tempfile::tempdir().unwrap();
    let id = "1".repeat(32);
    let digest = "2".repeat(64);
    let mark = |slot| {
        json!({
            "id": id, "parent": 10, "slot": slot, "pid": 11 + slot, "start": 14,
            "registration_sha256": digest,
        })
    };
    for slot in 0..3 {
        for label in ["ready", "release-tick"] {
            private_write(
                &files.path().join(format!("{label}-{slot}.json")),
                serde_json::to_vec(&mark(slot)).unwrap(),
            );
        }
    }
    assert!(verify_native_s2_marks(files.path(), 0, &mark(0)).is_ok());
    assert!(verify_native_s2_marks(files.path(), LEADER, &mark(LEADER)).is_err());
    let campaign = files.path().join("release-campaign-2.json");
    private_write(&campaign, serde_json::to_vec(&mark(1)).unwrap());
    assert!(verify_native_s2_marks(files.path(), LEADER, &mark(LEADER)).is_err());
    fs::write(campaign, serde_json::to_vec(&mark(LEADER)).unwrap()).unwrap();
    assert!(verify_native_s2_marks(files.path(), LEADER, &mark(LEADER)).is_ok());
    private_write(
        &files.path().join("release-campaign-0.json"),
        serde_json::to_vec(&mark(0)).unwrap(),
    );
    assert!(verify_native_s2_marks(files.path(), 0, &mark(0)).is_err());
}

fn verify_native_s2(root: &Path, pids: [u32; 3], id: &str, digest: &str) -> io::Result<Value> {
    let control = root.join("private/s2");
    if control.join("stop").try_exists()?
        || !id.bytes().all(|byte| byte.is_ascii_hexdigit())
        || id.len() != 32
    {
        return Err(invalid("V3 requires an admitted native S2 startup"));
    }
    let me = fs::read_to_string("/proc/self/stat")?;
    let parent = process_parent(&me)
        .filter(|parent| *parent > 1)
        .ok_or_else(|| invalid("missing V3 supervisor parent"))?;
    let roster = read_receipt(&control.join("roster.json"))?;
    let mut members = Vec::new();
    for (slot, pid) in pids.into_iter().enumerate() {
        let process = PathBuf::from(format!("/proc/{pid}"));
        let stat = fs::read_to_string(process.join("stat"))?;
        let start = task_start(&stat)
            .filter(|ticks| *ticks > 0)
            .ok_or_else(|| invalid("missing V3 participant start ticks"))?;
        if process_parent(&stat) != Some(parent) {
            return Err(invalid("V3 participant has a different supervisor parent"));
        }
        members.push(json!({"slot": slot, "pid": pid, "start": start}));
        let expected = json!({
            "id": id, "parent": parent, "slot": slot, "pid": pid, "start": start,
            "registration_sha256": digest,
        });
        verify_native_s2_marks(&control, slot, &expected)?;
        let grid = read_receipt(&control.join(format!("grid-{slot}.json")))?;
        let tid = grid["tid"]
            .as_u64()
            .filter(|tid| *tid > 0 && *tid <= u64::from(u32::MAX))
            .ok_or_else(|| invalid("missing native S2 reactor TID"))?;
        if grid != json!({"slot": slot, "pid": pid, "tid": tid})
            || fs::read_to_string(process.join(format!("task/{tid}/comm")))?.trim()
                != "hydracache-grid"
        {
            return Err(invalid(
                "native S2 reactor does not belong to the registered participant",
            ));
        }
    }
    if roster != json!({"id": id, "parent": parent, "members": members}) {
        return Err(invalid("V3 native S2 roster differs from the live members"));
    }
    Ok(roster)
}

fn publish_listener_receipts(root: &Path, pids: [u32; 3], digest: &str) -> io::Result<()> {
    // The historical reader's listener receipt is a projection of the native S2 marks.
    let output = root.join("listeners");
    DirBuilder::new().mode(0o700).create(&output)?;
    for (slot, pid) in pids.into_iter().enumerate() {
        private_write(
            &output.join(format!("ready-{slot}.json")),
            serde_json::to_vec(&member_identity(slot, pid, digest)).unwrap(),
        );
    }
    Ok(())
}

async fn wait_for_external_members(
    root: &Path,
    addresses: &[SocketAddr; 12],
    pids: [u32; 3],
    digest: &str,
    build_sha256: [u8; 32],
) -> io::Result<()> {
    for pid in pids {
        let executable = PathBuf::from(format!("/proc/{pid}/exe"));
        if hash_file(&executable) != build_sha256 {
            return Err(invalid("V3 member executable differs from registration"));
        }
    }
    let deadline = tokio::time::Instant::now() + Duration::from_secs(20);
    for (slot, pid) in pids.into_iter().enumerate() {
        let expected = member_identity(slot, pid, digest);
        loop {
            let path = root.join("results").join(format!("ready-{slot}.json"));
            let ready = match read_receipt(&path) {
                Ok(seen) if seen == expected => true,
                Ok(_) => return Err(invalid("V3 readiness receipt identity differs")),
                Err(error) if error.kind() == io::ErrorKind::NotFound => false,
                Err(error) => return Err(error),
            };
            let live = sockets(pid)?;
            if ready
                && [addresses[slot], addresses[6 + slot], addresses[9 + slot]]
                    .iter()
                    .all(|address| {
                        live.iter()
                            .any(|socket| socket.local == *address && socket.state == "0A")
                    })
            {
                break;
            }
            if root.join("stop").try_exists()? || tokio::time::Instant::now() >= deadline {
                return Err(invalid("stopped or missing V3 registered listeners"));
            }
            tokio::time::sleep(Duration::from_millis(40)).await;
        }
    }
    Ok(())
}

pub(super) async fn join_external(
    root: &Path,
    pids: [u32; 3],
    digest: &str,
) -> io::Result<ExternalMembers> {
    join_external_grid(root, pids, digest, false)
        .await
        .map(|(members, _)| members)
}

#[cfg(feature = "od7-p3")]
pub(super) async fn join_external_connect_only(
    root: &Path,
    pids: [u32; 3],
    digest: &str,
) -> io::Result<(ExternalMembers, Value)> {
    join_external_grid(root, pids, digest, true).await
}

async fn join_external_grid(
    root: &Path,
    pids: [u32; 3],
    digest: &str,
    connect_only: bool,
) -> io::Result<(ExternalMembers, Value)> {
    let roster = Roster::fixed();
    let addresses = roster.addresses();
    let private = root.join("private");
    let registration: Registration =
        serde_json::from_reader(File::open(private.join("r9-registration.json"))?)?;
    validate_external_registration(&registration, digest, &roster)?;
    wait_for_external_members(root, &addresses, pids, digest, registration.build_sha256).await?;
    let s2_roster = verify_native_s2(root, pids, &registration.id, digest)?;
    publish_listener_receipts(root, pids, digest)?;
    let http = ready_http(&addresses).await;
    let before = if connect_only {
        Some(observe_r11(root, &http, &registration, &roster, false, true).await)
    } else {
        None
    };
    let adapters = adapters(
        &addresses,
        &fs::read_to_string(private.join("cluster-ca.pem"))?,
        &fs::read_to_string(private.join("client.pem"))?,
        &fs::read_to_string(private.join("client.key"))?,
    );
    let generations = [75001, 75002, 75003];
    let mut clients = Vec::new();
    let mut attempts = if connect_only {
        Some(
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(root.join("connect-attempts.jsonl"))?,
        )
    } else {
        None
    };
    for (slot, (adapter, generation)) in adapters.iter().zip(generations).enumerate() {
        let client = if let Some(output) = &mut attempts {
            connect_observed(output, adapter, slot, pids[slot], digest, generation)
                .await
                .0
        } else {
            crate::connect_w10i_once(adapter, "w10i", generation)
                .await
                .map_err(io::Error::other)?
        };
        clients.push(client);
    }
    if let Some(attempts) = attempts {
        attempts.sync_data()?;
    }
    let mut captured = observe(
        root,
        &http,
        &registration,
        &roster,
        GridConnections {
            adapters: &adapters,
            pids,
            generations: &generations,
        },
        false,
        connect_only,
    )
    .await;
    if let Some((view, _, _, _, _)) = before {
        if captured["epoch"] != view.leader.epoch {
            return Err(invalid("R11 changed during connect-only attachment"));
        }
        captured["scope"] = json!("connect-only");
        captured["s2_roster"] = s2_roster;
        captured["opened_mono_ns"] = json!(monotonic_ns());
    }
    publish_grid(root, &captured);
    let members = ExternalMembers {
        clients,
        admin_addresses: std::array::from_fn(|slot| addresses[6 + slot]),
        names: roster.identities.to_vec(),
        member_pids: pids,
    };
    Ok((members, captured))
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

async fn owner_pages(
    http: &reqwest::Client,
    address: SocketAddr,
    epoch: u64,
    empty: bool,
) -> MemberPage {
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
                if empty {
                    assert_eq!(row["state"], "empty", "R11 requires empty partitions");
                    assert_eq!(row["certified_version"], 0, "R11 requires version zero");
                }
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

struct GridConnections<'a> {
    adapters: &'a [GrpcMtlsAdapter],
    pids: [u32; 3],
    generations: &'a [u64],
}

async fn observe_r11(
    root: &Path,
    http: &reqwest::Client,
    registration: &Registration,
    roster: &Roster,
    diagnostic: bool,
    empty: bool,
) -> (Authority, usize, Vec<MemberPage>, Vec<Owners>, String) {
    let addresses = roster.addresses();
    let view = authority(http, addresses[6]).await;
    assert_eq!(view.source, "live");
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
        pages.push(owner_pages(http, address, view.leader.epoch, empty).await);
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
    (view, actual, pages, owners, map_sha256)
}

async fn observe(
    root: &Path,
    http: &reqwest::Client,
    registration: &Registration,
    roster: &Roster,
    connections: GridConnections<'_>,
    diagnostic: bool,
    empty: bool,
) -> Value {
    let addresses = roster.addresses();
    let GridConnections {
        adapters,
        pids,
        generations,
    } = connections;
    let (view, actual, pages, owners, map_sha256) =
        observe_r11(root, http, registration, roster, diagnostic, empty).await;
    let registration_sha256 = registration_digest(registration);
    let members: Vec<_> = registration.members.iter().enumerate().map(|(slot, member)| {
        let pid = pids[slot];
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
        assert_eq!(adapters[slot].quickack_policy(), GrpcQuickAckPolicy::ValueAndWindowUpdate);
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

#[cfg(feature = "od7-p3")]
pub(super) async fn recheck_external_connect_only(
    root: &Path,
    pids: [u32; 3],
    digest: &str,
    before: &Value,
) -> io::Result<()> {
    let registration: Registration =
        serde_json::from_reader(File::open(root.join("private/r9-registration.json"))?)?;
    let roster = Roster::fixed();
    validate_external_registration(&registration, digest, &roster)?;
    let addresses = roster.addresses();
    wait_for_external_members(root, &addresses, pids, digest, registration.build_sha256).await?;
    if verify_native_s2(root, pids, &registration.id, digest)? != before["s2_roster"] {
        return Err(invalid("S2 roster changed during connect-only attachment"));
    }
    let http = ready_http(&addresses).await;
    let (view, actual, _, _, map_sha256) =
        observe_r11(root, &http, &registration, &roster, false, true).await;
    if before["leader_slot"] != actual
        || before["term"] != view.leader.term
        || before["epoch"] != view.leader.epoch
        || before["map_sha256"] != map_sha256
    {
        return Err(invalid("R11 changed during connect-only attachment"));
    }
    Ok(())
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
