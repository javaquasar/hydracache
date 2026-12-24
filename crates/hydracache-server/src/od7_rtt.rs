//! Opt-in R9 diagnostic transport on the cluster TLS listener.

use std::{
    collections::{BTreeMap, HashMap},
    fmt::Write,
    fs::File,
    io::{self, Read},
    net::{SocketAddr, TcpListener},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, LazyLock, Mutex, Weak,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use axum::{
    body::{to_bytes, Body},
    extract::{Extension, State},
    http::{header, HeaderMap, HeaderValue, StatusCode},
    response::{IntoResponse, Response},
    routing::post,
    Router,
};
use hydracache_cluster_transport_axum::{
    HYDRACACHE_HTTP_WIRE_VERSION, HYDRACACHE_WIRE_VERSION_HEADER,
};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use tokio::sync::watch;

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
mod local190;
#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
pub use local190::Local190TraceBatch;
#[cfg(test)]
pub(crate) mod tests;
mod tls;

pub const PATH: &str = "/cluster/diagnostics/rtt/v1";
pub const BODY_BYTES: usize = 64;
pub const DIRECTIONS: [(u8, u8); 6] = [(0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1)];
pub const PROBE_TIMEOUT: Duration = Duration::from_millis(100);

const REGISTRATION_ENV: &str = "HYDRACACHE_OD7_RTT_REGISTRATION";
const REGISTRATION_HEADER: &str = "x-hydracache-rtt-registration";
const VERSION_HEADER: &str = "x-hydracache-rtt-version";
const NODE_HEADER: &str = "x-hydracache-rtt-node";
const GENERATION_HEADER: &str = "x-hydracache-rtt-generation";
const BUILD_HEADER: &str = "x-hydracache-rtt-build";
const MAX_RUN_PHASES: usize = 32;
const REGISTRATION_POLL: Duration = Duration::from_millis(100);

/// The array index in a registration is the participant's wire slot.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Member {
    pub node_id: String,
    pub generation: u64,
    pub address: SocketAddr,
    pub tls_name: String,
    pub leaf_sha256: [u8; 32],
}

/// An operator supplies the same immutable registration to the three processes.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Registration {
    pub id: String,
    pub not_before_unix_ms: u64,
    pub expires_unix_ms: u64,
    pub build_sha256: [u8; 32],
    pub members: [Member; 3],
}

/// Paths to operator-trusted TLS roots and the local dual-use TLS identity.
pub struct TlsMaterial {
    pub ca_path: PathBuf,
    pub cert_path: PathBuf,
    pub key_path: PathBuf,
}

#[derive(Debug, thiserror::Error)]
pub enum RttError {
    #[error("R9 registration rejected: {0}")]
    Registration(&'static str),
    #[error("R9 TLS configuration rejected: {0}")]
    Tls(&'static str),
    #[error("R9 failed to read local registration, TLS material or executable: {0}")]
    Io(#[from] io::Error),
    #[error("R9 registration has invalid JSON: {0}")]
    Json(#[from] serde_json::Error),
    #[error("R9 registration is outside its validity interval")]
    Inactive,
    #[error("R9 endpoint is disabled")]
    Disabled,
    #[error("R9 request has invalid framing, direction or identity")]
    Request,
    #[error("R9 response has invalid framing, direction or identity")]
    Response,
    #[error("R9 peer returned HTTP {0}")]
    Http(StatusCode),
    #[error("R9 exchange timed out")]
    Timeout,
    #[error("R9 TLS or HTTP exchange failed: {0}")]
    Exchange(#[from] reqwest::Error),
}

#[derive(Clone)]
pub struct RttEndpoint {
    inner: Arc<Endpoint>,
}

struct Endpoint {
    registration: Registration,
    registration_header: HeaderValue,
    build_header: HeaderValue,
    slot: u8,
    expires: Instant,
    enabled: AtomicBool,
    server_tls: Arc<rustls::ServerConfig>,
    clients: [Option<reqwest::Client>; 3],
    received: Replay,
    sent: Replay,
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    local_190_trace: Option<local190::Trace>,
}

// Each ordered direction retains its high-water mark for each run and phase.
// The cap avoids unbounded retention or eviction that would permit a replay.
#[derive(Default)]
struct Replay(Mutex<BTreeMap<(u8, u64, bool), u64>>);

impl Replay {
    fn admit(&self, peer: u8, probe: Probe) -> bool {
        let mut entries = self.0.lock().expect("R9 replay state poisoned");
        let key = (peer, probe.run, probe.loaded);
        if let Some(last) = entries.get_mut(&key) {
            if probe.ordinal <= *last {
                return false;
            }
            *last = probe.ordinal;
            return true;
        }
        if entries
            .range((peer, 0, false)..=(peer, u64::MAX, true))
            .count()
            >= MAX_RUN_PHASES
        {
            return false;
        }
        entries.insert(key, probe.ordinal);
        true
    }
}

#[derive(Clone, Copy)]
struct Probe {
    run: u64,
    ordinal: u64,
    from: u8,
    to: u8,
    loaded: bool,
}

impl Probe {
    fn request(body: &[u8]) -> Option<Self> {
        let body: &[u8; BODY_BYTES] = body.try_into().ok()?;
        if &body[..8] != b"OD7RTTv1" || body[26] > 1 || body[27..].iter().any(|byte| *byte != 0) {
            return None;
        }
        let run = u64::from_be_bytes(body[8..16].try_into().unwrap());
        let ordinal = u64::from_be_bytes(body[16..24].try_into().unwrap());
        let (from, to) = DIRECTIONS[(ordinal % DIRECTIONS.len() as u64) as usize];
        if run == 0 || (body[24], body[25]) != (from, to) {
            return None;
        }
        Some(Self {
            run,
            ordinal,
            from,
            to,
            loaded: body[26] == 1,
        })
    }
}

fn unix_ms() -> Result<u64, RttError> {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .ok()
        .and_then(|duration| duration.as_millis().try_into().ok())
        .ok_or(RttError::Inactive)
}

impl Registration {
    fn validate(&self) -> Result<Instant, RttError> {
        if !valid_identifier(&self.id) || self.build_sha256 == [0; 32] {
            return Err(RttError::Registration("missing or malformed ID or build"));
        }
        for (index, member) in self.members.iter().enumerate() {
            if !valid_identifier(&member.node_id)
                || member.generation == 0
                || member.address.ip().is_unspecified()
                || member.address.port() == 0
                || rustls::pki_types::DnsName::try_from(member.tls_name.as_str()).is_err()
                || member.leaf_sha256 == [0; 32]
                || self.members[..index].iter().any(|other| {
                    member.node_id == other.node_id
                        || member.address == other.address
                        || member.leaf_sha256 == other.leaf_sha256
                })
            {
                return Err(RttError::Registration(
                    "invalid or duplicate member identity",
                ));
            }
        }
        let now = unix_ms()?;
        if now < self.not_before_unix_ms || now >= self.expires_unix_ms {
            return Err(RttError::Inactive);
        }
        Instant::now()
            .checked_add(Duration::from_millis(self.expires_unix_ms - now))
            .ok_or(RttError::Registration(
                "expiry exceeds the supported clock range",
            ))
    }
}

fn valid_identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-_.:".contains(&byte))
}

fn digest_header(value: &[u8; 32]) -> HeaderValue {
    let mut hex = String::with_capacity(64);
    for byte in value {
        write!(&mut hex, "{byte:02x}").expect("writing to a string succeeds");
    }
    HeaderValue::from_str(&hex).expect("hexadecimal digest is a valid header value")
}

/// Hash the executable image independently of the supplied registration.
pub fn runtime_build_sha256() -> Result<[u8; 32], RttError> {
    static BUILD: LazyLock<io::Result<[u8; 32]>> = LazyLock::new(hash_executable);
    BUILD
        .as_ref()
        .copied()
        .map_err(|error| io::Error::new(error.kind(), error.to_string()).into())
}

fn hash_executable() -> io::Result<[u8; 32]> {
    #[cfg(target_os = "linux")]
    let mut image = File::open("/proc/self/exe")?;
    #[cfg(not(target_os = "linux"))]
    let mut image = File::open(std::env::current_exe()?)?;
    let mut digest = Sha256::new();
    let mut buffer = vec![0; 64 * 1024];
    loop {
        let read = image.read(&mut buffer)?;
        if read == 0 {
            break;
        }
        digest.update(&buffer[..read]);
    }
    Ok(digest.finalize().into())
}

impl RttEndpoint {
    pub fn new(
        registration: Registration,
        node_id: &str,
        generation: u64,
        build_sha256: [u8; 32],
        tls: TlsMaterial,
    ) -> Result<Self, RttError> {
        let expires = registration.validate()?;
        let slot = registration
            .members
            .iter()
            .position(|member| member.node_id == node_id && member.generation == generation)
            .ok_or(RttError::Registration(
                "local node ID or generation differs",
            ))?;
        if registration.build_sha256 != build_sha256 {
            return Err(RttError::Registration("local executable build differs"));
        }
        let local = &registration.members[slot];
        let tls = tls::Identity::load(tls, local)?;
        let mut clients = [None, None, None];
        for (index, member) in registration.members.iter().enumerate() {
            if index != slot {
                clients[index] = Some(tls.client(member)?);
            }
        }
        let server_tls = tls.server()?;
        let registration_header =
            digest_header(&Sha256::digest(serde_json::to_vec(&registration)?).into());
        Ok(Self {
            inner: Arc::new(Endpoint {
                registration,
                registration_header,
                build_header: digest_header(&build_sha256),
                slot: slot as u8,
                expires,
                enabled: AtomicBool::new(true),
                server_tls,
                clients,
                received: Replay::default(),
                sent: Replay::default(),
                #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
                local_190_trace: None,
            }),
        })
    }

    pub fn slot(&self) -> u8 {
        self.inner.slot
    }

    #[doc(hidden)]
    pub fn registration(&self) -> &Registration {
        &self.inner.registration
    }

    #[doc(hidden)]
    pub fn registration_sha256(&self) -> &str {
        self.inner
            .registration_header
            .to_str()
            .expect("hexadecimal digest is ASCII")
    }

    /// Drain local server and client observations after all senders have settled.
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    #[doc(hidden)]
    pub fn drain_local_190_trace(&self) -> Option<Local190TraceBatch> {
        self.inner
            .local_190_trace
            .as_ref()
            .map(local190::Trace::drain)
    }

    pub(crate) fn active(&self) -> bool {
        self.inner.check_admission().is_ok()
    }

    /// Close admission immediately. Admitted exchanges retain the original deadline.
    pub fn disable(&self) {
        self.inner.enabled.store(false, Ordering::Release);
    }

    pub async fn exchange(
        &self,
        to: u8,
        request: [u8; BODY_BYTES],
    ) -> Result<[u8; BODY_BYTES], RttError> {
        let inner = &self.inner;
        inner.check_admission()?;
        let probe = Probe::request(&request).ok_or(RttError::Request)?;
        if (probe.from, probe.to) != (inner.slot, to) || !inner.sent.admit(to, probe) {
            return Err(RttError::Request);
        }
        let deadline = tokio::time::Instant::now() + PROBE_TIMEOUT;
        let result = tokio::time::timeout_at(deadline, inner.exchange(probe, request))
            .await
            .map_err(|_| RttError::Timeout)?;
        if tokio::time::Instant::now() >= deadline {
            return Err(RttError::Timeout);
        }
        result
    }

    pub fn serve(
        self,
        listener: TcpListener,
        base_routes: Router,
        shutdown: watch::Receiver<bool>,
    ) -> io::Result<tokio::task::JoinHandle<io::Result<()>>> {
        self.serve_with_handle(
            listener,
            base_routes,
            shutdown,
            axum_server::Handle::new(),
            #[cfg(target_os = "linux")]
            None,
        )
    }

    pub(crate) fn serve_with_handle(
        self,
        listener: TcpListener,
        base_routes: Router,
        shutdown: watch::Receiver<bool>,
        handle: axum_server::Handle<SocketAddr>,
        #[cfg(target_os = "linux")] first_pending: Option<
            tokio::sync::oneshot::Sender<Option<String>>,
        >,
    ) -> io::Result<tokio::task::JoinHandle<io::Result<()>>> {
        tls::serve(
            self,
            listener,
            base_routes,
            shutdown,
            handle,
            #[cfg(target_os = "linux")]
            first_pending,
        )
    }

    pub(crate) fn from_grid(
        node_id: &str,
        generation: u64,
        address: SocketAddr,
        tls: &crate::config::TlsConfig,
    ) -> Result<Option<(Self, PathBuf)>, RttError> {
        let Some(path) = std::env::var_os(REGISTRATION_ENV).map(PathBuf::from) else {
            return Ok(None);
        };
        if !tls.enabled {
            return Err(RttError::Tls(
                "registration requires a TLS cluster listener",
            ));
        }
        let endpoint = Self::new(
            read_registration(&path)?,
            node_id,
            generation,
            runtime_build_sha256()?,
            TlsMaterial {
                ca_path: tls
                    .ca_path
                    .clone()
                    .ok_or(RttError::Tls("missing cluster CA"))?,
                cert_path: tls
                    .cert_path
                    .clone()
                    .ok_or(RttError::Tls("missing cluster certificate"))?,
                key_path: tls
                    .key_path
                    .clone()
                    .ok_or(RttError::Tls("missing cluster private key"))?,
            },
        )?;
        if endpoint.inner.local().address != address {
            return Err(RttError::Registration(
                "local cluster listener address differs",
            ));
        }
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        let endpoint = {
            let mut endpoint = endpoint;
            let inner = Arc::get_mut(&mut endpoint.inner).expect("new R9 endpoint");
            inner.local_190_trace = local190::Trace::from_env(&inner.registration, inner.slot)?;
            endpoint
        };
        Ok(Some((endpoint, path)))
    }

    pub(crate) fn publish_grid(&self, address: SocketAddr) {
        let mut endpoints = GRID_ENDPOINTS.lock().expect("R9 grid endpoints poisoned");
        endpoints.retain(|_, endpoint| endpoint.strong_count() > 0);
        endpoints.insert(address, Arc::downgrade(&self.inner));
    }

    pub(crate) fn watch_grid_registration(
        &self,
        path: PathBuf,
        mut shutdown: watch::Receiver<bool>,
    ) {
        let endpoint = self.clone();
        tokio::spawn(async move {
            let mut ticks = tokio::time::interval(REGISTRATION_POLL);
            ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            loop {
                tokio::select! {
                    _ = shutdown.wait_for(|requested| *requested) => return,
                    _ = ticks.tick() => {}
                }
                if endpoint.inner.check_admission().is_err() {
                    return;
                }
                let path = path.clone();
                let observed = tokio::task::spawn_blocking(move || read_registration(&path)).await;
                if !matches!(observed, Ok(Ok(ref registration)) if registration == endpoint.registration())
                {
                    endpoint.disable();
                    return;
                }
            }
        });
    }
}

fn read_registration(path: &Path) -> Result<Registration, RttError> {
    const LIMIT: u64 = 16 * 1024;
    let mut bytes = Vec::new();
    File::open(path)?.take(LIMIT + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > LIMIT {
        return Err(RttError::Registration("registration exceeds size limit"));
    }
    Ok(serde_json::from_slice(&bytes)?)
}

static GRID_ENDPOINTS: LazyLock<Mutex<HashMap<SocketAddr, Weak<Endpoint>>>> =
    LazyLock::new(|| Mutex::new(HashMap::new()));

/// Resolve the diagnostic endpoint of a local grid listener in this process.
pub fn grid_endpoint(address: SocketAddr) -> Option<RttEndpoint> {
    GRID_ENDPOINTS
        .lock()
        .expect("R9 grid endpoints poisoned")
        .get(&address)
        .and_then(Weak::upgrade)
        .map(|inner| RttEndpoint { inner })
}

impl Endpoint {
    fn local(&self) -> &Member {
        &self.registration.members[usize::from(self.slot)]
    }

    fn check_validity(&self) -> Result<(), RttError> {
        let unix_ms = unix_ms()?;
        if unix_ms < self.registration.not_before_unix_ms
            || unix_ms >= self.registration.expires_unix_ms
            || Instant::now() >= self.expires
        {
            return Err(RttError::Inactive);
        }
        Ok(())
    }

    fn check_admission(&self) -> Result<(), RttError> {
        if !self.enabled.load(Ordering::Acquire) {
            return Err(RttError::Disabled);
        }
        self.check_validity()
    }

    fn headers(&self) -> HeaderMap {
        let local = self.local();
        let mut headers = HeaderMap::new();
        headers.insert(
            HYDRACACHE_WIRE_VERSION_HEADER,
            HYDRACACHE_HTTP_WIRE_VERSION.into(),
        );
        headers.insert(VERSION_HEADER, HeaderValue::from_static("1"));
        headers.insert(REGISTRATION_HEADER, self.registration_header.clone());
        headers.insert(BUILD_HEADER, self.build_header.clone());
        headers.insert(NODE_HEADER, HeaderValue::from_str(&local.node_id).unwrap());
        headers.insert(GENERATION_HEADER, local.generation.into());
        headers.insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/octet-stream"),
        );
        headers
    }

    fn check_identity(&self, headers: &HeaderMap, member: &Member) -> bool {
        single_header(headers, REGISTRATION_HEADER) == Some(&self.registration_header)
            && single_header(headers, BUILD_HEADER) == Some(&self.build_header)
            && single_header(headers, NODE_HEADER)
                .is_some_and(|node| node == member.node_id.as_str())
            && single_header(headers, GENERATION_HEADER)
                == Some(&HeaderValue::from(member.generation))
    }

    async fn exchange(
        &self,
        probe: Probe,
        request: [u8; BODY_BYTES],
    ) -> Result<[u8; BODY_BYTES], RttError> {
        let target = &self.registration.members[usize::from(probe.to)];
        let url = format!(
            "https://{}:{}{PATH}",
            target.tls_name,
            target.address.port()
        );
        let client = self.clients[usize::from(probe.to)]
            .as_ref()
            .ok_or(RttError::Request)?;
        let builder = client
            .post(url)
            .headers(self.headers())
            .body(request.to_vec());
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        let mut trace = self
            .local_190_trace
            .as_ref()
            .map(|trace| trace.client(probe));
        let mut response = builder.send().await?;
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        if let Some(trace) = &mut trace {
            trace.headers();
        }
        if response.status() != StatusCode::OK {
            return Err(RttError::Http(response.status()));
        }
        if check_versions(response.headers()).is_err()
            || !self.check_identity(response.headers(), target)
        {
            return Err(RttError::Response);
        }
        let mut expected = request;
        expected[27] = 1;
        let mut read = 0;
        while let Some(chunk) = response.chunk().await? {
            let end = read + chunk.len();
            if expected.get(read..end) != Some(chunk.as_ref()) {
                return Err(RttError::Response);
            }
            read = end;
        }
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        if let Some(trace) = &mut trace {
            trace.body_done();
        }
        if read != BODY_BYTES {
            return Err(RttError::Response);
        }
        self.check_validity()?;
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        if let Some(trace) = &mut trace {
            trace.verified();
        }
        Ok(expected)
    }
}

fn single_header<'a>(headers: &'a HeaderMap, name: &'static str) -> Option<&'a HeaderValue> {
    let mut values = headers.get_all(name).iter();
    let value = values.next()?;
    values.next().is_none().then_some(value)
}

fn check_versions(headers: &HeaderMap) -> Result<(), StatusCode> {
    for (name, version) in [
        (HYDRACACHE_WIRE_VERSION_HEADER, HYDRACACHE_HTTP_WIRE_VERSION),
        (VERSION_HEADER, 1),
    ] {
        if !headers.contains_key(name) {
            return Err(StatusCode::UPGRADE_REQUIRED);
        }
        let value = single_header(headers, name)
            .and_then(|value| value.to_str().ok())
            .and_then(|value| value.parse::<u16>().ok())
            .ok_or(StatusCode::BAD_REQUEST)?;
        if value != version {
            return Err(StatusCode::UPGRADE_REQUIRED);
        }
    }
    Ok(())
}

async fn reply(
    State(endpoint): State<RttEndpoint>,
    Extension(peer): Extension<tls::PeerLeaf>,
    headers: HeaderMap,
    body: Body,
) -> Result<Response, StatusCode> {
    let inner = &endpoint.inner;
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    let mut trace = inner.local_190_trace.as_ref().map(local190::Trace::server);
    inner
        .check_admission()
        .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    let (from, member) = inner
        .registration
        .members
        .iter()
        .enumerate()
        .find(|(slot, member)| {
            *slot != usize::from(inner.slot) && Some(member.leaf_sha256) == peer.0
        })
        .ok_or(StatusCode::UNAUTHORIZED)?;
    check_versions(&headers)?;
    if !inner.check_identity(&headers, member) {
        return Err(StatusCode::FORBIDDEN);
    }
    let body = tokio::time::timeout(PROBE_TIMEOUT, to_bytes(body, BODY_BYTES))
        .await
        .map_err(|_| StatusCode::REQUEST_TIMEOUT)?
        .map_err(|_| StatusCode::BAD_REQUEST)?;
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    if let Some(trace) = &mut trace {
        trace.body_ready();
    }
    let probe = Probe::request(&body).ok_or(StatusCode::BAD_REQUEST)?;
    if (probe.from, probe.to) != (from as u8, inner.slot)
        || !inner.received.admit(probe.from, probe)
    {
        return Err(StatusCode::BAD_REQUEST);
    }
    inner
        .check_validity()
        .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    if let Some(trace) = &mut trace {
        if trace.admit(probe).await {
            inner
                .check_validity()
                .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
        }
    }
    let mut answer: [u8; BODY_BYTES] = body[..].try_into().expect("validated R9 body length");
    answer[27] = 1;
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    let reply_ready_ns = trace.as_ref().map(|_| local190::monotonic_ns());
    let response = (inner.headers(), answer).into_response();
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    if let (Some(trace), Some(reply_ready_ns)) = (trace, reply_ready_ns) {
        trace.finish(probe, reply_ready_ns);
    }
    Ok(response)
}

fn routes(endpoint: RttEndpoint) -> Router {
    Router::new().route(PATH, post(reply)).with_state(endpoint)
}
