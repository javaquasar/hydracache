use std::sync::Arc;
#[cfg(target_os = "linux")]
use std::sync::OnceLock;
use std::time::Duration;

use async_trait::async_trait;
use futures_util::StreamExt;
use tokio::sync::{mpsc, watch};
use tokio_stream::wrappers::ReceiverStream;
use tonic::transport::{Certificate, Channel, ClientTlsConfig, Endpoint, Identity};

use crate::adapter::{AdapterConnection, ConnectionControl, TransportAdapter};
#[cfg(target_os = "linux")]
use crate::grpc_quickack::linux;
use crate::wire::client_plane_alpha_client::ClientPlaneAlphaClient;
use crate::{
    ClientConfig, ClientError, ErrorCode, GrpcQuickAckMetricsSnapshot, GrpcQuickAckPolicy,
    RetryAdvice, TransportKind,
};

pub(crate) const GRPC_REQUEST_TIMEOUT: Duration = Duration::from_secs(300);

/// Mandatory mTLS material for the gRPC HC/2 adapter.
#[derive(Clone)]
pub struct GrpcMtlsConfig {
    pub(crate) endpoint: String,
    pub(crate) server_name: String,
    pub(crate) ca_pem: Vec<u8>,
    pub(crate) client_certificate_pem: Vec<u8>,
    pub(crate) client_private_key_pem: Vec<u8>,
}

impl std::fmt::Debug for GrpcMtlsConfig {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("GrpcMtlsConfig")
            .field("endpoint", &self.endpoint)
            .field("server_name", &self.server_name)
            .field("ca_pem", &"[redacted]")
            .field("client_certificate_pem", &"[redacted]")
            .field("client_private_key_pem", &"[redacted]")
            .finish()
    }
}

impl GrpcMtlsConfig {
    /// Build fail-closed gRPC+mTLS material. No plaintext constructor exists.
    pub fn new(
        endpoint: impl Into<String>,
        server_name: impl Into<String>,
        ca_pem: impl Into<Vec<u8>>,
        client_certificate_pem: impl Into<Vec<u8>>,
        client_private_key_pem: impl Into<Vec<u8>>,
    ) -> Result<Self, ClientError> {
        let value = Self {
            endpoint: endpoint.into(),
            server_name: server_name.into(),
            ca_pem: ca_pem.into(),
            client_certificate_pem: client_certificate_pem.into(),
            client_private_key_pem: client_private_key_pem.into(),
        };
        let authority = value.endpoint.strip_prefix("https://");
        if authority.is_none_or(|authority| authority.is_empty() || authority.contains('/'))
            || value.endpoint.contains('@')
            || value.endpoint.contains('?')
            || value.endpoint.contains('#')
            || value.server_name.trim().is_empty()
            || value.server_name.chars().any(char::is_control)
            || value.ca_pem.is_empty()
            || value.client_certificate_pem.is_empty()
            || value.client_private_key_pem.is_empty()
        {
            return Err(ClientError::new(
                ErrorCode::InvalidRequest,
                RetryAdvice::Never,
                "invalid or incomplete gRPC mTLS configuration",
            ));
        }
        Ok(value)
    }
}

/// Generated gRPC bidirectional adapter over mandatory mTLS.
#[derive(Debug)]
pub struct GrpcMtlsAdapter {
    config: GrpcMtlsConfig,
    #[cfg(target_os = "linux")]
    quickack_policy: GrpcQuickAckPolicy,
    #[cfg(target_os = "linux")]
    quickack_metrics: OnceLock<Arc<linux::Metrics>>,
}

impl GrpcMtlsAdapter {
    /// Create the adapter from validated mTLS material.
    pub const fn new(config: GrpcMtlsConfig) -> Self {
        Self {
            config,
            #[cfg(target_os = "linux")]
            quickack_policy: GrpcQuickAckPolicy::ValueAndWindowUpdate,
            #[cfg(target_os = "linux")]
            quickack_metrics: OnceLock::new(),
        }
    }

    /// Choose the transport and triggers used by future Linux connections.
    /// Changing the policy starts a separate set of metrics. Other platforms
    /// keep the standard mTLS transport.
    pub fn with_quickack_policy(self, policy: GrpcQuickAckPolicy) -> Self {
        #[cfg(target_os = "linux")]
        if self.quickack_policy != policy {
            return Self {
                quickack_policy: policy,
                quickack_metrics: OnceLock::new(),
                ..self
            };
        }
        #[cfg(not(target_os = "linux"))]
        let _ = policy;
        self
    }

    /// Return the effective transport and trigger policy on this platform.
    pub const fn quickack_policy(&self) -> GrpcQuickAckPolicy {
        #[cfg(target_os = "linux")]
        {
            self.quickack_policy
        }
        #[cfg(not(target_os = "linux"))]
        {
            GrpcQuickAckPolicy::Standard
        }
    }

    /// Read cumulative counts shared by this adapter and its clones across connects.
    /// Independently constructed adapters have independent counts. Read after
    /// traffic settles to reconcile attempts with observed outcomes.
    pub fn quickack_metrics(&self) -> GrpcQuickAckMetricsSnapshot {
        #[cfg(target_os = "linux")]
        if let Some(metrics) = self.quickack_metrics.get() {
            return metrics.snapshot();
        }
        GrpcQuickAckMetricsSnapshot::default()
    }
}

impl Clone for GrpcMtlsAdapter {
    fn clone(&self) -> Self {
        Self {
            config: self.config.clone(),
            #[cfg(target_os = "linux")]
            quickack_policy: self.quickack_policy,
            #[cfg(target_os = "linux")]
            quickack_metrics: if self.quickack_policy == GrpcQuickAckPolicy::Standard {
                OnceLock::new()
            } else {
                OnceLock::from(Arc::clone(self.quickack_metrics.get_or_init(Arc::default)))
            },
        }
    }
}

#[derive(Debug)]
struct GrpcControl {
    close: watch::Sender<bool>,
    #[cfg(target_os = "linux")]
    binding: Option<Arc<linux::SocketBinding>>,
}

impl ConnectionControl for GrpcControl {
    fn close(&self) {
        #[cfg(target_os = "linux")]
        if let Some(binding) = &self.binding {
            binding.retire();
        }
        let _ = self.close.send(true);
    }
}

#[cfg(target_os = "linux")]
impl Drop for GrpcControl {
    fn drop(&mut self) {
        if let Some(binding) = &self.binding {
            binding.retire();
        }
    }
}

#[async_trait]
impl TransportAdapter for GrpcMtlsAdapter {
    fn kind(&self) -> TransportKind {
        TransportKind::GrpcBidirectional
    }

    async fn connect(&self, config: &ClientConfig) -> Result<AdapterConnection, ClientError> {
        let endpoint = Endpoint::from_shared(self.config.endpoint.clone())
            .map_err(|_| transport_error("invalid gRPC endpoint"))?;
        #[cfg(target_os = "linux")]
        let (channel, binding) = match self.quickack_policy {
            GrpcQuickAckPolicy::Standard => (
                self.connect_standard(endpoint, config.connect_timeout)
                    .await?,
                None,
            ),
            policy => {
                let (channel, binding) = linux::connect(
                    endpoint.uri().clone(),
                    &self.config,
                    config.connect_timeout,
                    policy,
                    Arc::clone(self.quickack_metrics.get_or_init(Arc::default)),
                )
                .await?;
                (channel, Some(binding))
            }
        };
        #[cfg(not(target_os = "linux"))]
        let channel = self
            .connect_standard(endpoint, config.connect_timeout)
            .await?;
        let mut client = ClientPlaneAlphaClient::new(channel)
            .max_decoding_message_size(config.limits.max_inbound_message_bytes)
            .max_encoding_message_size(config.limits.max_inbound_message_bytes);
        let (outbound, outbound_rx) = mpsc::channel(config.limits.max_outbound_frames);
        let (close_tx, mut close_rx) = watch::channel(false);
        #[cfg(target_os = "linux")]
        let mut reader_close = close_rx.clone();
        let request_stream = ReceiverStream::new(outbound_rx).take_until(async move {
            while close_rx.changed().await.is_ok() {
                if *close_rx.borrow() {
                    break;
                }
            }
        });
        #[cfg(feature = "od7-stream-trace")]
        let request_stream = request_stream.inspect(|envelope: &crate::wire::ClientEnvelope| {
            if matches!(
                envelope.message,
                Some(crate::wire::client_envelope::Message::Invocation(_))
            ) {
                crate::od7_stream_trace::record(
                    envelope.connection_generation,
                    envelope.correlation_id,
                    "grpc_send_poll",
                );
            }
        });
        let mut response = client
            .open(request_stream)
            .await
            .map_err(|_| transport_error("gRPC HC/2 stream open failed"))?
            .into_inner();
        let (inbound_tx, inbound) = mpsc::channel(config.limits.max_outbound_frames);
        #[cfg(target_os = "linux")]
        let control_binding = binding.as_ref().map(|binding| Arc::clone(binding.socket()));
        #[cfg(target_os = "linux")]
        let generations = (config.protocol_generation, config.connection_generation);
        #[cfg(target_os = "linux")]
        let reader_inbound = inbound_tx.clone();
        let read = async move {
            loop {
                match response.message().await {
                    Ok(Some(envelope)) => {
                        #[cfg(feature = "od7-stream-trace")]
                        if matches!(
                            envelope.message,
                            Some(crate::wire::server_envelope::Message::Invocation(_))
                        ) {
                            crate::od7_stream_trace::record(
                                envelope.connection_generation,
                                envelope.correlation_id,
                                "grpc_decoded_response",
                            );
                        }
                        #[cfg(target_os = "linux")]
                        let sent = match &binding {
                            Some(binding) => {
                                binding
                                    .socket()
                                    .forward_envelope(&inbound_tx, envelope, generations)
                                    .await
                            }
                            None => inbound_tx.send(Ok(envelope)).await.is_ok(),
                        };
                        #[cfg(not(target_os = "linux"))]
                        let sent = inbound_tx.send(Ok(envelope)).await.is_ok();
                        if !sent {
                            break;
                        }
                    }
                    Ok(None) => {
                        #[cfg(target_os = "linux")]
                        if let Some(binding) = &binding {
                            binding.socket().retire();
                        }
                        let _ = inbound_tx
                            .send(Err(transport_error("gRPC HC/2 stream closed")))
                            .await;
                        break;
                    }
                    Err(_) => {
                        #[cfg(target_os = "linux")]
                        if let Some(binding) = &binding {
                            binding.socket().retire();
                        }
                        let _ = inbound_tx
                            .send(Err(transport_error("gRPC HC/2 receive failed")))
                            .await;
                        break;
                    }
                }
            }
        };
        #[cfg(target_os = "linux")]
        tokio::spawn(async move {
            tokio::select! {
                biased;
                _ = reader_close.wait_for(|closed| *closed) => {}
                _ = reader_inbound.closed() => {}
                () = read => {}
            }
        });
        #[cfg(not(target_os = "linux"))]
        tokio::spawn(read);
        Ok(AdapterConnection::new(
            outbound,
            inbound,
            Arc::new(GrpcControl {
                close: close_tx,
                #[cfg(target_os = "linux")]
                binding: control_binding,
            }),
        ))
    }
}

impl GrpcMtlsAdapter {
    async fn connect_standard(
        &self,
        endpoint: Endpoint,
        connect_timeout: Duration,
    ) -> Result<Channel, ClientError> {
        let tls = ClientTlsConfig::new()
            .ca_certificate(Certificate::from_pem(&self.config.ca_pem))
            .identity(Identity::from_pem(
                &self.config.client_certificate_pem,
                &self.config.client_private_key_pem,
            ))
            .domain_name(self.config.server_name.clone());
        endpoint
            .connect_timeout(connect_timeout)
            .timeout(GRPC_REQUEST_TIMEOUT)
            .tls_config(tls)
            .map_err(|_| transport_error("invalid gRPC TLS policy"))?
            .connect()
            .await
            .map_err(|_| transport_error("gRPC mTLS connection failed"))
    }
}

pub(crate) const fn transport_error(detail: &'static str) -> ClientError {
    ClientError::new(
        ErrorCode::Unavailable,
        RetryAdvice::ReconnectIdempotent,
        detail,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn valid(endpoint: &str) -> Result<GrpcMtlsConfig, ClientError> {
        GrpcMtlsConfig::new(endpoint, "localhost", b"ca", b"certificate", b"private-key")
    }

    #[test]
    fn mtls_configuration_rejects_plaintext_paths_credentials_and_missing_material() {
        assert!(valid("https://localhost:9443").is_ok());
        for endpoint in [
            "http://localhost:9443",
            "https://localhost:9443/path",
            "https://user@localhost:9443",
            "https://localhost:9443?query",
            "https://localhost:9443#fragment",
        ] {
            assert!(
                valid(endpoint).is_err(),
                "accepted unsafe endpoint {endpoint}"
            );
        }
        assert!(GrpcMtlsConfig::new("https://localhost:9443", "localhost", [], [], []).is_err());
    }

    #[test]
    fn debug_output_never_contains_credentials() {
        let config = GrpcMtlsConfig::new(
            "https://localhost:9443",
            "localhost",
            b"secret-ca",
            b"secret-cert",
            b"secret-key",
        )
        .unwrap();
        let debug = format!("{config:?}");
        assert!(!debug.contains("secret"));
        assert_eq!(debug.matches("[redacted]").count(), 3);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn adapter_clones_share_metrics_created_before_the_first_connect() {
        let adapter = GrpcMtlsAdapter::new(valid("https://localhost:9443").unwrap());
        assert_eq!(
            adapter.quickack_policy(),
            GrpcQuickAckPolicy::ValueAndWindowUpdate
        );
        assert!(adapter.quickack_metrics.get().is_none());
        let clone = adapter.clone();
        assert!(Arc::ptr_eq(
            adapter.quickack_metrics.get().unwrap(),
            clone.quickack_metrics.get().unwrap(),
        ));
        assert_eq!(
            adapter.quickack_metrics(),
            GrpcQuickAckMetricsSnapshot::default()
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn selecting_a_different_policy_starts_independent_metrics() {
        let adapter = GrpcMtlsAdapter::new(valid("https://localhost:9443").unwrap());
        let clone = adapter.clone();
        let same_policy = clone.with_quickack_policy(adapter.quickack_policy());
        assert!(Arc::ptr_eq(
            adapter.quickack_metrics.get().unwrap(),
            same_policy.quickack_metrics.get().unwrap(),
        ));
        let disabled = same_policy.with_quickack_policy(GrpcQuickAckPolicy::Disabled);
        assert_eq!(disabled.quickack_policy(), GrpcQuickAckPolicy::Disabled);
        let clone = disabled.clone();
        assert!(!Arc::ptr_eq(
            adapter.quickack_metrics.get().unwrap(),
            clone.quickack_metrics.get().unwrap(),
        ));
        let standard = clone.with_quickack_policy(GrpcQuickAckPolicy::Standard);
        assert_eq!(standard.quickack_policy(), GrpcQuickAckPolicy::Standard);
        assert!(standard.clone().quickack_metrics.get().is_none());
        assert_eq!(standard.quickack_metrics(), Default::default());
    }

    #[cfg(not(target_os = "linux"))]
    #[test]
    fn other_platforms_report_no_quickack_activity() {
        let adapter = GrpcMtlsAdapter::new(valid("https://localhost:9443").unwrap());
        assert_eq!(adapter.quickack_policy(), GrpcQuickAckPolicy::Standard);
        let adapter = adapter.with_quickack_policy(GrpcQuickAckPolicy::ValueAndWindowUpdate);
        assert_eq!(adapter.quickack_policy(), GrpcQuickAckPolicy::Standard);
        assert_eq!(
            adapter.quickack_metrics(),
            GrpcQuickAckMetricsSnapshot::default()
        );
    }
}
