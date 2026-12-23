use std::io;
use std::os::fd::{AsFd, OwnedFd};
use std::pin::Pin;
use std::sync::atomic::{
    AtomicU64,
    Ordering::{Acquire, Relaxed, Release},
};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};
use std::time::{Duration, Instant};

use http::{uri::Scheme, Uri};
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::rt::TokioIo;
use socket2::SockRef;
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::sync::mpsc;
use tokio_rustls::rustls::{
    self,
    pki_types::{pem::PemObject, CertificateDer, PrivateKeyDer, ServerName},
    RootCertStore,
};
use tokio_rustls::TlsConnector;
use tonic::transport::{Channel, Endpoint};
use tower::{service_fn, ServiceExt};

use crate::grpc::{transport_error, GRPC_REQUEST_TIMEOUT};
use crate::wire::{invocation_response, server_envelope, ServerEnvelope};
use crate::{
    ClientError, GrpcMtlsConfig, GrpcQuickAckMetricsSnapshot, GrpcQuickAckPolicy,
    GrpcQuickAckTriggerSnapshot,
};

const ALPN_H2: &[u8] = b"h2";
const WARNING_INTERVAL: Duration = Duration::from_secs(60);

#[derive(Debug, Default)]
pub(crate) struct Metrics {
    value: TriggerMetrics,
    window_update: TriggerMetrics,
    bind_warning: WarningLimit,
}

impl Metrics {
    pub(crate) fn snapshot(&self) -> GrpcQuickAckMetricsSnapshot {
        GrpcQuickAckMetricsSnapshot {
            value: self.value.snapshot(),
            window_update: self.window_update.snapshot(),
        }
    }
}

#[derive(Debug, Default)]
struct TriggerMetrics {
    attempts: AtomicU64,
    successes: AtomicU64,
    failures: AtomicU64,
    unbound: AtomicU64,
    skipped: AtomicU64,
    warning: WarningLimit,
}

impl TriggerMetrics {
    fn snapshot(&self) -> GrpcQuickAckTriggerSnapshot {
        // Read published outcomes first so their preceding attempts are visible.
        let successes = self.successes.load(Acquire);
        let failures = self.failures.load(Acquire);
        GrpcQuickAckTriggerSnapshot {
            attempts: self.attempts.load(Relaxed),
            successes,
            failures,
            unbound: self.unbound.load(Relaxed),
            skipped: self.skipped.load(Relaxed),
        }
    }
}

#[derive(Debug, Default)]
struct WarningLimit(Mutex<Option<Instant>>);

impl WarningLimit {
    fn allow(&self, now: Instant) -> bool {
        let mut last = self.0.lock().expect("QUICKACK warning mutex poisoned");
        if last.is_none_or(|last| now.saturating_duration_since(last) >= WARNING_INTERVAL) {
            *last = Some(now);
            return true;
        }
        false
    }

    fn warn(&self, operation: &'static str, error: &io::Error, detail: &'static str) {
        if self.allow(Instant::now()) {
            tracing::warn!(operation, error_kind = ?error.kind(), errno = ?error.raw_os_error(), "{detail}");
        }
    }
}

#[derive(Debug)]
enum SocketState {
    Bound(OwnedFd),
    Unbound,
    Retired,
}

#[derive(Debug)]
pub(crate) struct SocketBinding {
    state: Mutex<SocketState>,
    policy: GrpcQuickAckPolicy,
    metrics: Arc<Metrics>,
}

impl SocketBinding {
    fn new(socket: io::Result<OwnedFd>, policy: GrpcQuickAckPolicy, metrics: Arc<Metrics>) -> Self {
        let state = match socket {
            Ok(socket) => SocketState::Bound(socket),
            Err(error) => {
                if policy != GrpcQuickAckPolicy::Disabled {
                    metrics.bind_warning.warn(
                        "bind",
                        &error,
                        "could not duplicate TCP socket for QUICKACK",
                    );
                }
                SocketState::Unbound
            }
        };
        Self {
            state: Mutex::new(state),
            policy,
            metrics,
        }
    }

    pub(crate) fn retire(&self) {
        *self.state.lock().expect("QUICKACK socket mutex poisoned") = SocketState::Retired;
    }

    pub(crate) async fn forward_envelope(
        &self,
        inbound: &mpsc::Sender<Result<ServerEnvelope, ClientError>>,
        envelope: ServerEnvelope,
        generations: (u32, u64),
    ) -> bool {
        self.observe_value(&envelope, generations);
        inbound.send(Ok(envelope)).await.is_ok()
    }

    fn observe_value(&self, envelope: &ServerEnvelope, generations: (u32, u64)) {
        let Some(server_envelope::Message::Invocation(invocation)) = &envelope.message else {
            return;
        };
        if !matches!(
            invocation.result,
            Some(invocation_response::Result::Value(_))
        ) {
            return;
        }
        let metrics = &self.metrics.value;
        if (envelope.generation, envelope.connection_generation) != generations
            || !matches!(
                self.policy,
                GrpcQuickAckPolicy::Value | GrpcQuickAckPolicy::ValueAndWindowUpdate
            )
        {
            metrics.skipped.fetch_add(1, Relaxed);
            return;
        }
        self.arm(metrics, "value");
    }

    fn observe_read(&self, observation: ReadObservation) {
        let metrics = &self.metrics.window_update;
        if observation.skipped != 0 {
            metrics.skipped.fetch_add(observation.skipped, Relaxed);
        }
        if observation.standalone {
            if matches!(
                self.policy,
                GrpcQuickAckPolicy::WindowUpdate | GrpcQuickAckPolicy::ValueAndWindowUpdate
            ) {
                self.arm(metrics, "window_update");
            } else {
                metrics.skipped.fetch_add(1, Relaxed);
            }
        }
    }

    fn arm(&self, metrics: &TriggerMetrics, operation: &'static str) {
        let result = {
            let state = self.state.lock().expect("QUICKACK socket mutex poisoned");
            match &*state {
                SocketState::Bound(socket) => {
                    metrics.attempts.fetch_add(1, Relaxed);
                    SockRef::from(socket).set_tcp_quickack(true)
                }
                SocketState::Unbound => {
                    metrics.unbound.fetch_add(1, Relaxed);
                    return;
                }
                SocketState::Retired => {
                    metrics.skipped.fetch_add(1, Relaxed);
                    return;
                }
            }
        };
        match result {
            Ok(()) => {
                metrics.successes.fetch_add(1, Release);
            }
            Err(error) => {
                metrics.failures.fetch_add(1, Release);
                metrics
                    .warning
                    .warn(operation, &error, "TCP QUICKACK option failed");
            }
        }
    }
}

pub(crate) struct RetireBinding(Arc<SocketBinding>);

impl RetireBinding {
    pub(crate) fn socket(&self) -> &Arc<SocketBinding> {
        &self.0
    }
}

impl Drop for RetireBinding {
    fn drop(&mut self) {
        self.0.retire();
    }
}

fn tls_policy(config: &GrpcMtlsConfig) -> Result<(TlsConnector, ServerName<'static>), ClientError> {
    let invalid = |_| transport_error("invalid gRPC TLS policy");
    let mut roots = RootCertStore::empty();
    // Match tonic's PEM handling and use only the explicitly configured trust roots.
    let ca = CertificateDer::pem_slice_iter(&config.ca_pem)
        .collect::<Result<Vec<_>, _>>()
        .map_err(invalid)?;
    roots.add_parsable_certificates(ca);
    if roots.is_empty() {
        return Err(transport_error("invalid gRPC TLS policy"));
    }
    let chain = CertificateDer::pem_slice_iter(&config.client_certificate_pem)
        .collect::<Result<Vec<_>, _>>()
        .map_err(invalid)?;
    let key = PrivateKeyDer::from_pem_slice(&config.client_private_key_pem).map_err(invalid)?;
    let provider = rustls::crypto::CryptoProvider::get_default()
        .cloned()
        .unwrap_or_else(|| Arc::new(rustls::crypto::ring::default_provider()));
    let mut tls = rustls::ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .map_err(|_| transport_error("invalid gRPC TLS policy"))?
        .with_root_certificates(roots)
        .with_client_auth_cert(chain, key)
        .map_err(|_| transport_error("invalid gRPC TLS policy"))?;
    tls.alpn_protocols.push(ALPN_H2.into());
    let server_name = ServerName::try_from(config.server_name.clone())
        .map_err(|_| transport_error("invalid gRPC TLS policy"))?;
    Ok((TlsConnector::from(Arc::new(tls)), server_name))
}

pub(crate) async fn connect(
    https_uri: Uri,
    config: &GrpcMtlsConfig,
    timeout: Duration,
    policy: GrpcQuickAckPolicy,
    metrics: Arc<Metrics>,
) -> Result<(Channel, RetireBinding), ClientError> {
    let mut tcp = HttpConnector::new();
    tcp.enforce_http(false);
    tcp.set_nodelay(true);
    tcp.set_connect_timeout(Some(timeout));
    let (tls, server_name) = tls_policy(config)?;
    let tcp = tcp
        .oneshot(https_uri.clone())
        .await
        .map_err(|_| transport_error("gRPC mTLS connection failed"))?
        .into_inner();
    let binding = RetireBinding(Arc::new(SocketBinding::new(
        tcp.as_fd().try_clone_to_owned(),
        policy,
        metrics,
    )));
    let tls = tokio::time::timeout(timeout, tls.connect(server_name, tcp))
        .await
        .map_err(|_| transport_error("gRPC mTLS connection failed"))?
        .map_err(|_| transport_error("gRPC mTLS connection failed"))?;
    if tls.get_ref().1.alpn_protocol() != Some(ALPN_H2) {
        return Err(transport_error("gRPC mTLS connection failed"));
    }

    // Tonic's custom connector skips its own TLS layer for this internal URI.
    // The connector's sole I/O value has completed authenticated TLS, and the
    // original HTTPS origin supplies the request authority and scheme.
    let mut connector_uri = https_uri.clone().into_parts();
    connector_uri.scheme = Some(Scheme::HTTP);
    let connector_uri =
        Uri::from_parts(connector_uri).map_err(|_| transport_error("invalid gRPC endpoint"))?;
    let mut authenticated = Some(TokioIo::new(ObservedRead::new(tls, Arc::clone(&binding.0))));
    let channel = Endpoint::from(connector_uri)
        .origin(https_uri)
        .connect_timeout(timeout)
        .timeout(GRPC_REQUEST_TIMEOUT)
        .connect_with_connector(service_fn(move |_| {
            std::future::ready(
                authenticated
                    .take()
                    .ok_or_else(|| io::Error::other("authenticated gRPC socket already consumed")),
            )
        }))
        .await
        .map_err(|_| transport_error("gRPC mTLS connection failed"))?;
    Ok((channel, binding))
}

#[derive(Default, Debug, PartialEq, Eq)]
struct ReadObservation {
    standalone: bool,
    skipped: u64,
}

const FRAME_HEADER_LEN: usize = 9;
const WINDOW_UPDATE: u8 = 8;

/// Tracks server HTTP/2 framing at the authenticated plaintext boundary.
/// Only header bytes are retained. The payload is advanced by length.
#[derive(Default)]
struct FrameReads {
    header: [u8; FRAME_HEADER_LEN],
    header_len: usize,
    payload_left: usize,
    unidentified_reads: u64,
}

impl FrameReads {
    fn observe(&mut self, mut bytes: &[u8]) -> ReadObservation {
        let starts_aligned = self.header_len == 0 && self.payload_left == 0;
        let mut contains_window_update = false;
        let mut contains_other = false;
        let mut skipped = 0;
        while !bytes.is_empty() {
            if self.payload_left != 0 {
                let taken = self.payload_left.min(bytes.len());
                // h2 rejects a zero increment after masking the reserved bit.
                // A split payload is already ineligible by its read boundaries.
                if self.header[3] == WINDOW_UPDATE && self.payload_len() == 4 && taken == 4 {
                    contains_other |= bytes[0] & 0x7f == 0 && bytes[1..4] == [0, 0, 0];
                }
                bytes = &bytes[taken..];
                self.payload_left -= taken;
            } else {
                let prev_len = self.header_len;
                let taken = (FRAME_HEADER_LEN - prev_len).min(bytes.len());
                self.header_len += taken;
                self.header[prev_len..self.header_len].copy_from_slice(&bytes[..taken]);
                bytes = &bytes[taken..];
                if self.header_len < 4 {
                    if !contains_window_update {
                        self.unidentified_reads += 1;
                    }
                    break;
                }
                if prev_len < 4 {
                    if self.header[3] == WINDOW_UPDATE {
                        skipped += self.unidentified_reads;
                    }
                    self.unidentified_reads = 0;
                }
                if self.header_len == FRAME_HEADER_LEN {
                    self.payload_left = self.payload_len();
                    self.header_len = 0;
                }
            }
            let is_window_update = self.header[3] == WINDOW_UPDATE;
            contains_window_update |= is_window_update;
            contains_other |= !is_window_update || self.payload_len() != 4;
        }
        let ends_aligned = self.header_len == 0 && self.payload_left == 0;
        let standalone =
            starts_aligned && ends_aligned && contains_window_update && !contains_other;
        if contains_window_update && !standalone {
            skipped += 1;
        }
        ReadObservation {
            standalone,
            skipped,
        }
    }

    fn payload_len(&self) -> usize {
        u32::from_be_bytes([0, self.header[0], self.header[1], self.header[2]]) as usize
    }
}

#[cfg(test)]
mod tests;

struct ObservedRead<I> {
    io: I,
    binding: RetireBinding,
    frames: FrameReads,
}

impl<I> ObservedRead<I> {
    fn new(io: I, binding: Arc<SocketBinding>) -> Self {
        Self {
            io,
            binding: RetireBinding(binding),
            frames: FrameReads::default(),
        }
    }
}

impl<I: AsyncRead + Unpin> AsyncRead for ObservedRead<I> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let start = buf.filled().len();
        let result = Pin::new(&mut self.io).poll_read(cx, buf);
        if matches!(result, Poll::Ready(Ok(()))) && buf.filled().len() > start {
            let observation = self.frames.observe(&buf.filled()[start..]);
            self.binding.0.observe_read(observation);
        }
        result
    }
}

impl<I: AsyncWrite + Unpin> AsyncWrite for ObservedRead<I> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.io).poll_write(cx, buf)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.io).poll_flush(cx)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        self.binding.0.retire();
        Pin::new(&mut self.io).poll_shutdown(cx)
    }

    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bufs: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.io).poll_write_vectored(cx, bufs)
    }

    fn is_write_vectored(&self) -> bool {
        self.io.is_write_vectored()
    }
}
