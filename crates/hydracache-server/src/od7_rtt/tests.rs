use std::{fs, net::Ipv4Addr};

use axum::routing::get;
use rcgen::{
    BasicConstraints, CertificateParams, CertifiedIssuer, ExtendedKeyUsagePurpose, IsCa, KeyPair,
};

use super::*;

pub(crate) struct Loopback {
    pub(crate) endpoints: [RttEndpoint; 3],
    pub(crate) addresses: [SocketAddr; 3],
    _directory: tempfile::TempDir,
    _shutdown: watch::Sender<bool>,
}

impl Loopback {
    pub(crate) async fn start() -> Self {
        Self::start_with(10 * 60 * 1000).await
    }

    async fn start_with(lifetime_ms: u64) -> Self {
        Self::start_with_setup(lifetime_ms, |_| {}).await
    }

    pub(super) async fn start_with_setup(
        lifetime_ms: u64,
        setup: impl Fn(&mut RttEndpoint),
    ) -> Self {
        let listeners: [TcpListener; 3] = std::array::from_fn(|_| {
            let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
            listener.set_nonblocking(true).unwrap();
            listener
        });
        let addresses = std::array::from_fn(|slot| listeners[slot].local_addr().unwrap());
        let directory = tempfile::tempdir().unwrap();
        let mut ca_params = CertificateParams::default();
        ca_params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        let ca = CertifiedIssuer::self_signed(ca_params, KeyPair::generate().unwrap()).unwrap();
        fs::write(directory.path().join("ca.pem"), ca.pem()).unwrap();
        let members = std::array::from_fn(|slot| {
            let leaf = issue(&directory, &ca, slot);
            Member {
                node_id: format!("member-{slot}"),
                generation: (slot + 1) as u64,
                address: addresses[slot],
                tls_name: "localhost".to_owned(),
                leaf_sha256: leaf,
            }
        });
        // A valid CA-signed certificate that belongs to no member slot.
        issue(&directory, &ca, 3);
        let build_sha256 = runtime_build_sha256().unwrap();
        let now = unix_ms().unwrap();
        let registration = Registration {
            id: "local-r9-loopback".to_owned(),
            not_before_unix_ms: now,
            expires_unix_ms: now + lifetime_ms,
            build_sha256,
            members,
        };
        let endpoints: [RttEndpoint; 3] = std::array::from_fn(|slot| {
            let member = &registration.members[slot];
            let mut endpoint = RttEndpoint::new(
                registration.clone(),
                &member.node_id,
                member.generation,
                build_sha256,
                material(&directory, slot),
            )
            .unwrap();
            setup(&mut endpoint);
            endpoint
        });
        let (shutdown, receiver) = watch::channel(false);
        for (endpoint, listener) in endpoints.iter().zip(listeners) {
            let unrelated = Router::new().route("/unrelated", get(|| async { "unchanged" }));
            endpoint
                .clone()
                .serve(listener, unrelated, receiver.clone())
                .unwrap();
        }
        Self {
            endpoints,
            addresses,
            _directory: directory,
            _shutdown: shutdown,
        }
    }

    fn authenticated_client(&self, slot: usize, target: usize) -> &reqwest::Client {
        self.endpoints[slot].inner.clients[target].as_ref().unwrap()
    }

    fn url(&self, slot: usize, path: &str) -> String {
        format!("https://localhost:{}{path}", self.addresses[slot].port())
    }
}

fn material(directory: &tempfile::TempDir, slot: usize) -> TlsMaterial {
    TlsMaterial {
        ca_path: directory.path().join("ca.pem"),
        cert_path: directory.path().join(format!("member-{slot}.pem")),
        key_path: directory.path().join(format!("member-{slot}.key")),
    }
}

fn issue(
    directory: &tempfile::TempDir,
    ca: &CertifiedIssuer<'_, KeyPair>,
    slot: usize,
) -> [u8; 32] {
    let paths = material(directory, slot);
    let key = KeyPair::generate().unwrap();
    let mut params =
        CertificateParams::new(vec!["localhost".to_owned(), "127.0.0.1".to_owned()]).unwrap();
    params.extended_key_usages = vec![
        ExtendedKeyUsagePurpose::ServerAuth,
        ExtendedKeyUsagePurpose::ClientAuth,
    ];
    let cert = params.signed_by(&key, ca).unwrap();
    fs::write(paths.cert_path, cert.pem()).unwrap();
    fs::write(paths.key_path, key.serialize_pem()).unwrap();
    tls::fingerprint(cert.der())
}

pub(super) fn body(run: u64, ordinal: u64, loaded: bool) -> [u8; BODY_BYTES] {
    let (from, to) = DIRECTIONS[(ordinal % 6) as usize];
    let mut bytes = [0; BODY_BYTES];
    bytes[..8].copy_from_slice(b"OD7RTTv1");
    bytes[8..16].copy_from_slice(&run.to_be_bytes());
    bytes[16..24].copy_from_slice(&ordinal.to_be_bytes());
    bytes[24..27].copy_from_slice(&[from, to, loaded.into()]);
    bytes
}

#[tokio::test]
async fn real_rtt_all_directions_then_disable() {
    let nodes = Loopback::start().await;
    for (ordinal, (from, to)) in DIRECTIONS.into_iter().enumerate() {
        let request = body(7, ordinal as u64, false);
        let mut expected = request;
        expected[27] = 1;
        assert_eq!(
            nodes.endpoints[usize::from(from)]
                .exchange(to, request)
                .await
                .unwrap(),
            expected
        );
    }
    assert!(matches!(
        nodes.endpoints[0].exchange(1, body(7, 0, false)).await,
        Err(RttError::Request)
    ));
    nodes.endpoints[1].disable();
    assert!(matches!(
        nodes.endpoints[0].exchange(1, body(7, 6, false)).await,
        Err(RttError::Http(StatusCode::SERVICE_UNAVAILABLE))
    ));
    assert!(matches!(
        nodes.endpoints[1].exchange(0, body(8, 2, false)).await,
        Err(RttError::Disabled)
    ));
}

#[tokio::test]
async fn rtt_requires_transport_identity_and_strict_validated_request() {
    let nodes = Loopback::start().await;
    let registration = nodes.endpoints[0].registration();
    let target = &registration.members[1];
    let headers = nodes.endpoints[0].inner.headers();
    let url = nodes.url(1, PATH);
    let ca = fs::read(material(&nodes._directory, 0).ca_path).unwrap();
    let unauthenticated = reqwest::Client::builder()
        .no_proxy()
        .resolve("localhost", target.address)
        .add_root_certificate(reqwest::Certificate::from_pem(&ca).unwrap())
        .build()
        .unwrap();
    let response = unauthenticated
        .get(nodes.url(1, "/unrelated"))
        .send()
        .await
        .unwrap();
    assert_eq!(response.text().await.unwrap(), "unchanged");
    let response = unauthenticated
        .post(&url)
        .headers(headers.clone())
        .body(body(7, 0, false).to_vec())
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

    let material = material(&nodes._directory, 3);
    let pem = fs::read(&material.cert_path).unwrap();
    use rustls::pki_types::pem::PemObject;
    let rogue_pin =
        tls::fingerprint(&rustls::pki_types::CertificateDer::from_pem_slice(&pem).unwrap());
    let rogue = tls::Identity::load(
        material,
        &Member {
            leaf_sha256: rogue_pin,
            ..registration.members[0].clone()
        },
    )
    .unwrap()
    .client(target)
    .unwrap();
    let response = rogue
        .post(&url)
        .headers(headers.clone())
        .body(body(7, 0, false).to_vec())
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

    let http = nodes.authenticated_client(0, 1);
    let cases = [
        (
            HYDRACACHE_WIRE_VERSION_HEADER,
            None,
            StatusCode::UPGRADE_REQUIRED,
        ),
        (
            HYDRACACHE_WIRE_VERSION_HEADER,
            Some("2"),
            StatusCode::UPGRADE_REQUIRED,
        ),
        (
            HYDRACACHE_WIRE_VERSION_HEADER,
            Some("bad"),
            StatusCode::BAD_REQUEST,
        ),
        (VERSION_HEADER, Some("2"), StatusCode::UPGRADE_REQUIRED),
        (GENERATION_HEADER, Some("99"), StatusCode::FORBIDDEN),
        (NODE_HEADER, Some("other-node"), StatusCode::FORBIDDEN),
        (BUILD_HEADER, Some("other-build"), StatusCode::FORBIDDEN),
        (
            REGISTRATION_HEADER,
            Some("other-registration"),
            StatusCode::FORBIDDEN,
        ),
    ];
    for (name, value, status) in cases {
        let mut headers = headers.clone();
        headers.remove(name);
        if let Some(value) = value {
            headers.insert(name, HeaderValue::from_static(value));
        }
        let response = http
            .post(&url)
            .headers(headers)
            .body(body(7, 0, false).to_vec())
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), status, "{name} {value:?}");
    }
    let mut corrupted = body(7, 0, false);
    corrupted[63] = 1;
    for malformed in [
        vec![0; 63],
        vec![0; 65],
        corrupted.to_vec(),
        body(7, 4, false).to_vec(),
    ] {
        let response = http
            .post(&url)
            .headers(headers.clone())
            .body(malformed)
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
    }
    let request = body(7, 0, false).to_vec();
    for status in [StatusCode::OK, StatusCode::BAD_REQUEST] {
        let response = http
            .post(&url)
            .headers(headers.clone())
            .body(request.clone())
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), status);
    }
}

#[tokio::test]
async fn rtt_checks_server_pin_and_the_complete_registration() {
    let nodes = Loopback::start().await;
    let registration = nodes.endpoints[0].registration().clone();
    let mut different_pin = registration.clone();
    different_pin.members[1].leaf_sha256 = [123; 32];
    let mut different_cohort = registration.clone();
    different_cohort.members[2].generation += 1;
    let local = &registration.members[0];
    let try_endpoint = |registration, generation, build| {
        RttEndpoint::new(
            registration,
            &local.node_id,
            generation,
            build,
            material(&nodes._directory, 0),
        )
    };
    let impostor_server =
        try_endpoint(different_pin, local.generation, registration.build_sha256).unwrap();
    assert!(matches!(
        impostor_server.exchange(1, body(12, 0, false)).await,
        Err(RttError::Exchange(_))
    ));
    let different_cohort = try_endpoint(
        different_cohort,
        local.generation,
        registration.build_sha256,
    )
    .unwrap();
    assert!(matches!(
        different_cohort.exchange(1, body(12, 0, false)).await,
        Err(RttError::Http(StatusCode::FORBIDDEN))
    ));
    assert!(matches!(
        try_endpoint(
            registration.clone(),
            local.generation + 1,
            registration.build_sha256
        ),
        Err(RttError::Registration(_))
    ));
    assert!(matches!(
        try_endpoint(registration.clone(), local.generation, [5; 32]),
        Err(RttError::Registration(_))
    ));
    let mut expired = registration.clone();
    expired.expires_unix_ms = unix_ms().unwrap();
    assert!(matches!(
        try_endpoint(expired, local.generation, registration.build_sha256),
        Err(RttError::Inactive)
    ));
    let mut shared_identity = registration.clone();
    shared_identity.members[1].leaf_sha256 = local.leaf_sha256;
    assert!(matches!(
        try_endpoint(shared_identity, local.generation, registration.build_sha256),
        Err(RttError::Registration(_))
    ));
}

#[tokio::test]
async fn rtt_legacy_listener_returns_not_found_without_fallback() {
    let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
    let nodes = Loopback::start().await;
    let mut registration = nodes.endpoints[0].registration().clone();
    let legacy = TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
    legacy.set_nonblocking(true).unwrap();
    registration.members[1].address = legacy.local_addr().unwrap();
    let actual = material(&nodes._directory, 1);
    let config =
        axum_server::tls_rustls::RustlsConfig::from_pem_file(actual.cert_path, actual.key_path)
            .await
            .unwrap();
    let server = axum_server::from_tcp_rustls(legacy, config).unwrap();
    let handle = axum_server::Handle::new();
    let routes = Router::new().route("/unrelated", get(|| async { "unchanged" }));
    let task = tokio::spawn(
        server
            .handle(handle.clone())
            .serve(routes.into_make_service()),
    );
    let local = registration.members[0].clone();
    let build = registration.build_sha256;
    let endpoint = RttEndpoint::new(
        registration,
        &local.node_id,
        local.generation,
        build,
        material(&nodes._directory, 0),
    )
    .unwrap();
    assert!(matches!(
        endpoint.exchange(1, body(7, 0, false)).await,
        Err(RttError::Http(StatusCode::NOT_FOUND))
    ));
    handle.graceful_shutdown(Some(Duration::ZERO));
    task.await.unwrap().unwrap();
}

#[tokio::test]
async fn rtt_registration_removal_revokes_only_diagnostic_admission() {
    let nodes = Loopback::start().await;
    let registration = nodes._directory.path().join("registration.json");
    fs::write(
        &registration,
        serde_json::to_vec(nodes.endpoints[1].registration()).unwrap(),
    )
    .unwrap();
    nodes.endpoints[1].watch_grid_registration(registration.clone(), nodes._shutdown.subscribe());
    nodes.endpoints[0]
        .exchange(1, body(90, 0, false))
        .await
        .unwrap();
    fs::remove_file(registration).unwrap();
    tokio::time::timeout(Duration::from_secs(2), async {
        while nodes.endpoints[1].inner.enabled.load(Ordering::Acquire) {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap();
    assert!(matches!(
        nodes.endpoints[0].exchange(1, body(90, 6, false)).await,
        Err(RttError::Http(StatusCode::SERVICE_UNAVAILABLE))
    ));
    let ordinary_response = nodes
        .authenticated_client(0, 1)
        .get(nodes.url(1, "/unrelated"))
        .send()
        .await
        .unwrap();
    assert_eq!(ordinary_response.text().await.unwrap(), "unchanged");
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn rtt_live_grid_uses_runtime_identity_and_retains_cluster_routes() {
    const CHILD: &str = "HYDRACACHE_OD7_RTT_GRID_TEST_CHILD";
    if let Some(file) = std::env::var_os(CHILD) {
        assert_live_grid(
            Path::new(&file),
            std::env::var_os(REGISTRATION_ENV).is_some(),
        )
        .await;
        return;
    }

    // The opt-in is consumed by real member startup. A test subprocess keeps
    // the environment independent from other native server tests.
    let fixture = Loopback::start().await;
    let mut registration = fixture.endpoints[0].registration().clone();
    let reserved: [TcpListener; 3] =
        std::array::from_fn(|_| TcpListener::bind((Ipv4Addr::LOCALHOST, 0)).unwrap());
    for (member, listener) in registration.members.iter_mut().zip(&reserved) {
        member.address = listener.local_addr().unwrap();
        member.node_id = format!("member-127-0-0-1-{}", member.address.port());
        member.generation = 1;
    }
    let file = fixture
        ._directory
        .path()
        .join("live-grid-registration.json");
    fs::write(&file, serde_json::to_vec(&registration).unwrap()).unwrap();
    drop(reserved);
    for registered in [false, true] {
        let mut command = tokio::process::Command::new(std::env::current_exe().unwrap());
        command
            .arg("--exact")
            .arg("od7_rtt::tests::rtt_live_grid_uses_runtime_identity_and_retains_cluster_routes")
            .arg("--nocapture")
            .env(CHILD, &file)
            .env_remove("HYDRACACHE_GRID_INPROC")
            .env_remove("OD7_R9_DIR")
            .env_remove("OD7_R9_SLOT")
            .env_remove("OD7_LOCAL_189_DIR")
            .env_remove("OD7_LOCAL_189_SLOT")
            .env_remove("OD7_LOCAL_190_TRACE")
            .env_remove("OD7_LOCAL_190_HOLD")
            .kill_on_drop(true);
        if registered {
            command.env(REGISTRATION_ENV, &file);
        } else {
            command.env_remove(REGISTRATION_ENV);
        }
        let output = tokio::time::timeout(Duration::from_secs(30), command.output())
            .await
            .expect("live grid test deadline")
            .unwrap();
        assert!(
            output.status.success(),
            "registered={registered}\n{}\n{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr)
        );
    }
}

#[cfg(target_os = "linux")]
async fn assert_live_grid(file: &Path, registered: bool) {
    use crate::{ClusterAuthConfig, ServerConfig, ServerRole, ServerRuntime, TlsConfig};
    use hydracache_cluster_transport_axum::{
        HYDRACACHE_NODE_KEY_ID_HEADER, HYDRACACHE_NODE_TOKEN_HEADER,
    };

    let registration = read_registration(file).unwrap();
    let directory = file.parent().unwrap();
    let first = &registration.members[0];
    let no_tls = RttEndpoint::from_grid(
        &first.node_id,
        first.generation,
        first.address,
        &TlsConfig::default(),
    );
    if registered {
        assert!(matches!(no_tls, Err(RttError::Tls(_))));
    } else {
        assert!(matches!(no_tls, Ok(None)));
    }

    let token_file = directory.join("grid-token");
    fs::write(&token_file, "local-grid-test-token\n").unwrap();
    let seeds: Vec<_> = registration
        .members
        .iter()
        .map(|member| member.address.to_string())
        .collect();
    let members = registration
        .members
        .iter()
        .enumerate()
        .map(|(slot, member)| {
            let config = ServerConfig {
                role: ServerRole::Member,
                cluster_addr: member.address,
                node_id: Some(member.node_id.clone()),
                seeds: seeds.clone(),
                storage_dir: Some(directory.join(format!("live-grid-{registered}-{slot}"))),
                tls: TlsConfig {
                    enabled: true,
                    ca_path: Some(directory.join("ca.pem")),
                    cert_path: Some(directory.join(format!("member-{slot}.pem"))),
                    key_path: Some(directory.join(format!("member-{slot}.key"))),
                    acknowledge_insecure: false,
                },
                cluster_auth: ClusterAuthConfig {
                    key_id: Some("local-grid-test".to_owned()),
                    token_file: Some(token_file.clone()),
                    ..ClusterAuthConfig::default()
                },
                ..ServerConfig::default()
            };
            tokio::task::spawn_blocking(move || ServerRuntime::new(config).unwrap().start())
        })
        .collect::<Vec<_>>();
    let members = futures_util::future::join_all(members).await;
    let members: Vec<_> = members.into_iter().map(Result::unwrap).collect();
    let ca = reqwest::Certificate::from_pem(&fs::read(directory.join("ca.pem")).unwrap()).unwrap();
    let ordinary = reqwest::Client::builder()
        .no_proxy()
        .add_root_certificate(ca)
        .build()
        .unwrap();
    let base = format!("https://{}", first.address);
    let response = ordinary
        .get(format!(
            "{base}{}",
            crate::CLUSTER_MANAGEMENT_CAPABILITIES_PATH
        ))
        .header(HYDRACACHE_WIRE_VERSION_HEADER, "1")
        .header(HYDRACACHE_NODE_KEY_ID_HEADER, "local-grid-test")
        .header(HYDRACACHE_NODE_TOKEN_HEADER, "local-grid-test-token")
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    if !registered {
        for member in &registration.members {
            assert!(grid_endpoint(member.address).is_none());
        }
        let response = ordinary
            .post(format!("{base}{PATH}"))
            .header(HYDRACACHE_WIRE_VERSION_HEADER, "1")
            .header(HYDRACACHE_NODE_KEY_ID_HEADER, "local-grid-test")
            .header(HYDRACACHE_NODE_TOKEN_HEADER, "local-grid-test-token")
            .body(body(110, 2, false).to_vec())
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        return;
    }

    let endpoints = registration
        .members
        .each_ref()
        .map(|member| grid_endpoint(member.address).unwrap());
    let response = ordinary
        .post(format!("{base}{PATH}"))
        .headers(endpoints[1].inner.headers())
        .header(HYDRACACHE_NODE_KEY_ID_HEADER, "local-grid-test")
        .header(HYDRACACHE_NODE_TOKEN_HEADER, "local-grid-test-token")
        .body(body(111, 2, false).to_vec())
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

    for (ordinal, (from, to)) in DIRECTIONS.into_iter().enumerate() {
        let request = body(110, ordinal as u64, false);
        let mut expected = request;
        expected[27] = 1;
        assert_eq!(
            endpoints[usize::from(from)]
                .exchange(to, request)
                .await
                .unwrap(),
            expected
        );
    }
    assert!(members.iter().all(|member| member.admin_status().quorum_ok));
}
