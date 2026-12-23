//! Exercise both QUICKACK triggers through authenticated HTTP/2 reads.
#![cfg(target_os = "linux")]

use std::sync::Arc;
use std::time::{Duration, UNIX_EPOCH};

use bytes::{BufMut, Bytes, BytesMut};
use hydracache_client_hc2::adapter::TransportAdapter;
use hydracache_client_hc2::wire::{
    client_envelope, invocation_request, invocation_response, server_envelope, ClientEnvelope,
    HandshakeAck, InvocationResponse, MutationResult, ResponseMeta, ServerEnvelope, ValueResult,
};
use hydracache_client_hc2::{
    ClientConfig, GrpcMtlsAdapter, GrpcMtlsConfig, GrpcQuickAckPolicy, Hc2Client,
};
use prost::Message;
use rcgen::{
    BasicConstraints, CertificateParams, CertifiedIssuer, ExtendedKeyUsagePurpose, IsCa, KeyPair,
};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::time::timeout;
use tokio_rustls::rustls::{
    crypto::ring, pki_types::PrivatePkcs8KeyDer, server::WebPkiClientVerifier, RootCertStore,
    ServerConfig,
};
use tokio_rustls::TlsAcceptor;

#[derive(Clone, Copy, PartialEq, Eq)]
enum Peer {
    Valid,
    WrongName,
    WrongCa,
    WrongClientCa,
    NoH2,
}

fn endpoints(port: u16, peer: Peer) -> (TlsAcceptor, GrpcMtlsAdapter) {
    let mut params = CertificateParams::new(Vec::<String>::new()).unwrap();
    params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
    let ca = CertifiedIssuer::self_signed(params.clone(), KeyPair::generate().unwrap()).unwrap();
    let issue = |purpose| {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::new(vec!["localhost".to_owned()]).unwrap();
        params.extended_key_usages = vec![purpose];
        (params.signed_by(&key, &ca).unwrap(), key)
    };
    let (server_cert, server_key) = issue(ExtendedKeyUsagePurpose::ServerAuth);
    let (client_cert, client_key) = if peer == Peer::WrongClientCa {
        let untrusted_ca =
            CertifiedIssuer::self_signed(params.clone(), KeyPair::generate().unwrap()).unwrap();
        let key = KeyPair::generate().unwrap();
        let mut client = CertificateParams::new(vec!["localhost".to_owned()]).unwrap();
        client.extended_key_usages = vec![ExtendedKeyUsagePurpose::ClientAuth];
        (client.signed_by(&key, &untrusted_ca).unwrap(), key)
    } else {
        issue(ExtendedKeyUsagePurpose::ClientAuth)
    };
    let provider = Arc::new(ring::default_provider());
    let mut roots = RootCertStore::empty();
    roots.add(ca.der().clone()).unwrap();
    let verifier = WebPkiClientVerifier::builder_with_provider(Arc::new(roots), provider.clone())
        .build()
        .unwrap();
    let mut server = ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_client_cert_verifier(verifier)
        .with_single_cert(
            vec![server_cert.der().clone()],
            PrivatePkcs8KeyDer::from(server_key.serialize_der()).into(),
        )
        .unwrap();
    if peer != Peer::NoH2 {
        server.alpn_protocols = vec![b"h2".to_vec()];
    }
    let trust = if peer == Peer::WrongCa {
        CertifiedIssuer::self_signed(params, KeyPair::generate().unwrap())
            .unwrap()
            .pem()
    } else {
        ca.pem()
    };
    let name = if peer == Peer::WrongName {
        "other.invalid"
    } else {
        "localhost"
    };
    let config = GrpcMtlsConfig::new(
        format!("https://127.0.0.1:{port}"),
        name,
        trust,
        client_cert.pem(),
        client_key.serialize_pem(),
    )
    .unwrap();
    (
        TlsAcceptor::from(Arc::new(server)),
        GrpcMtlsAdapter::new(config),
    )
}

// Seeing the peer acknowledge SETTINGS proves the previous plaintext read
// finished. The following grant is delivered in a separate TLS write.
async fn wait_for_settings_ack(io: &mut (impl AsyncRead + Unpin)) {
    loop {
        let frame = read_frame(io).await;
        if frame.kind == 4 && frame.flags == 1 {
            assert!(frame.payload.is_empty());
            return;
        }
    }
}

struct Frame {
    kind: u8,
    flags: u8,
    stream: u32,
    payload: Vec<u8>,
}

async fn read_frame(io: &mut (impl AsyncRead + Unpin)) -> Frame {
    let mut header = [0; 9];
    io.read_exact(&mut header).await.unwrap();
    let size = u32::from_be_bytes([0, header[0], header[1], header[2]]) as usize;
    assert!(size <= 16_384);
    let mut payload = vec![0; size];
    io.read_exact(&mut payload).await.unwrap();
    Frame {
        kind: header[3],
        flags: header[4],
        stream: u32::from_be_bytes(header[5..9].try_into().unwrap()) & 0x7fff_ffff,
        payload,
    }
}

async fn write_frame(
    io: &mut (impl AsyncWrite + Unpin),
    kind: u8,
    flags: u8,
    stream: u32,
    payload: &[u8],
) {
    assert!(payload.len() <= 16_384);
    let size = (payload.len() as u32).to_be_bytes();
    let mut frame = Vec::with_capacity(9 + payload.len());
    frame.extend_from_slice(&size[1..]);
    frame.extend([kind, flags]);
    frame.extend(stream.to_be_bytes());
    frame.extend_from_slice(payload);
    io.write_all(&frame).await.unwrap();
    io.flush().await.unwrap();
}

async fn start_h2(io: &mut (impl AsyncRead + AsyncWrite + Unpin)) {
    let mut preface = [0; 24];
    io.read_exact(&mut preface).await.unwrap();
    assert_eq!(&preface, b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n");
    write_frame(io, 4, 0, 0, &[]).await;
}

fn append_grpc(out: &mut BytesMut, envelope: &ServerEnvelope) {
    out.put_u8(0);
    out.put_u32(envelope.encoded_len().try_into().unwrap());
    envelope.encode(out).unwrap();
}

async fn read_grpc(
    io: &mut (impl AsyncRead + Unpin),
    stream: u32,
    pending: &mut BytesMut,
) -> ClientEnvelope {
    loop {
        if pending.len() >= 5 {
            assert_eq!(pending[0], 0);
            let size = u32::from_be_bytes(pending[1..5].try_into().unwrap()) as usize;
            assert!(size <= 16_384);
            if pending.len() >= 5 + size {
                let message = pending.split_to(5 + size);
                return ClientEnvelope::decode(&message[5..]).unwrap();
            }
        }
        let frame = read_frame(io).await;
        if frame.kind == 0 && frame.stream == stream {
            assert_eq!(frame.flags & 8, 0, "unexpected padded DATA frame");
            pending.extend(frame.payload);
        }
    }
}

#[tokio::test]
async fn authenticated_standalone_grants_rearm_before_grpc_delivers_a_value() {
    for policy in [
        GrpcQuickAckPolicy::WindowUpdate,
        GrpcQuickAckPolicy::ValueAndWindowUpdate,
    ] {
        timeout(Duration::from_secs(8), async {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let (tls, adapter) = endpoints(listener.local_addr().unwrap().port(), Peer::Valid);
            let adapter = adapter.with_quickack_policy(policy);
            let dialer = adapter.clone();
            let opening = tokio::spawn(async move {
                dialer
                    .connect(&ClientConfig::new("ack-probe", "tenant-a"))
                    .await
            });
            let (tcp, _) = listener.accept().await.unwrap();
            let mut stream = tls.accept(tcp).await.unwrap();
            assert_eq!(stream.get_ref().1.alpn_protocol(), Some(b"h2".as_slice()));
            assert_eq!(stream.get_ref().1.server_name(), Some("localhost"));
            assert!(stream
                .get_ref()
                .1
                .peer_certificates()
                .is_some_and(|c| !c.is_empty()));
            start_h2(&mut stream).await;
            wait_for_settings_ack(&mut stream).await;
            assert_eq!(adapter.quickack_metrics().window_update.attempts, 0);
            let grant = [0, 0, 4, 8, 0, 0, 0, 0, 0, 0, 0, 0, 1];
            for count in 1..=2 {
                stream.write_all(&grant).await.unwrap();
                stream.flush().await.unwrap();
                loop {
                    let grant = adapter.quickack_metrics().window_update;
                    assert_eq!(grant.unbound, 0);
                    assert_eq!(grant.failures, 0);
                    if grant.successes >= count {
                        break;
                    }
                    assert!(!opening.is_finished());
                    tokio::task::yield_now().await;
                }
                let metrics = adapter.quickack_metrics();
                assert_eq!(metrics.value.attempts, 0);
                assert_eq!(metrics.window_update.attempts, count);
                assert_eq!(metrics.window_update.successes, count);
                assert_eq!(metrics.window_update.unbound, 0);
                assert_eq!(metrics.window_update.failures, 0);
            }
            eprintln!(
                "HC2_QUICKACK_GRANTS {policy:?} {:?}",
                adapter.quickack_metrics()
            );
            opening.abort();
            assert!(matches!(opening.await, Err(error) if error.is_cancelled()));
            // The one-shot connector must let the incomplete stream go on cancellation.
            let mut discard = Vec::new();
            let result = stream.read_to_end(&mut discard).await;
            if let Err(error) = result {
                assert!(matches!(
                    error.kind(),
                    std::io::ErrorKind::UnexpectedEof | std::io::ErrorKind::ConnectionReset
                ));
            }
        })
        .await
        .expect("grant or connection retirement stalled");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn two_values_in_one_data_frame_rearm_and_deliver_both_results() {
    for policy in [
        GrpcQuickAckPolicy::Standard,
        GrpcQuickAckPolicy::Disabled,
        GrpcQuickAckPolicy::Value,
        GrpcQuickAckPolicy::WindowUpdate,
        GrpcQuickAckPolicy::ValueAndWindowUpdate,
    ] {
        coalesced_invocation_results(policy).await;
    }
}

async fn coalesced_invocation_results(policy: GrpcQuickAckPolicy) {
    const KEY_A: &[u8] = b"coalesced-a";
    const KEY_B: &[u8] = b"coalesced-b";
    const KEY_MISS: &[u8] = b"coalesced-missing";
    const KEY_MUTATION: &[u8] = b"coalesced-mutation";
    const VALUE_A: &[u8] = b"\x00first\xff";
    const VALUE_B: &[u8] = b"\xffsecond\x00\x01";
    const EXPIRY_A: u64 = 1_931_231_234_123;
    const EXPIRY_B: u64 = 1_941_234_567_891;

    timeout(Duration::from_secs(8), async {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let (tls, adapter) = endpoints(listener.local_addr().unwrap().port(), Peer::Valid);
        let adapter = adapter.with_quickack_policy(policy);
        assert_eq!(adapter.quickack_policy(), policy);
        let dialer = adapter.clone();
        let mut config = ClientConfig::new("coalesced-values", "tenant-a");
        config.connection_generation = 21;
        let opening = tokio::spawn(async move { Hc2Client::connect(&dialer, config).await });
        let (tcp, _) = listener.accept().await.unwrap();
        let mut stream = tls.accept(tcp).await.unwrap();
        assert_eq!(stream.get_ref().1.alpn_protocol(), Some(b"h2".as_slice()));
        assert_eq!(stream.get_ref().1.server_name(), Some("localhost"));
        assert!(stream
            .get_ref()
            .1
            .peer_certificates()
            .is_some_and(|c| !c.is_empty()));
        start_h2(&mut stream).await;
        let stream_id = loop {
            let frame = read_frame(&mut stream).await;
            if frame.kind == 1 {
                assert_ne!(frame.stream, 0);
                break frame.stream;
            }
        };

        // HPACK static :status 200, then literal content-type application/grpc.
        let mut response_headers = vec![0x88, 0, 12];
        response_headers.extend_from_slice(b"content-type");
        response_headers.push(16);
        response_headers.extend_from_slice(b"application/grpc");
        write_frame(&mut stream, 1, 4, stream_id, &response_headers).await;

        let mut pending = BytesMut::new();
        let request = read_grpc(&mut stream, stream_id, &mut pending).await;
        let Some(client_envelope::Message::Handshake(handshake)) = request.message else {
            panic!("expected HC/2 handshake");
        };
        let mut ack = BytesMut::new();
        append_grpc(
            &mut ack,
            &ServerEnvelope {
                generation: request.generation,
                connection_generation: request.connection_generation,
                correlation_id: request.correlation_id,
                message: Some(server_envelope::Message::Handshake(HandshakeAck {
                    generation: request.generation,
                    connection_generation: request.connection_generation,
                    cluster_id: "coalesced-values-cluster".into(),
                    accepted: handshake.requested,
                    topology_epoch: 1,
                    ..HandshakeAck::default()
                })),
            },
        );
        write_frame(&mut stream, 0, 0, stream_id, &ack).await;
        let client = opening.await.unwrap().unwrap();
        assert_eq!(adapter.quickack_metrics().value, Default::default());

        let reply = async {
            let mut replies = Vec::new();
            for _ in 0..4 {
                let request = read_grpc(&mut stream, stream_id, &mut pending).await;
                let Some(client_envelope::Message::Invocation(invocation)) = request.message else {
                    panic!("expected HC/2 invocation");
                };
                let result = match invocation.operation {
                    Some(invocation_request::Operation::Get(get)) => {
                        let (found, value, expiry) = match get.key.as_ref() {
                            KEY_A => (true, VALUE_A, EXPIRY_A),
                            KEY_B => (true, VALUE_B, EXPIRY_B),
                            KEY_MISS => (false, b"".as_slice(), 0),
                            _ => panic!("unexpected GET key"),
                        };
                        invocation_response::Result::Value(ValueResult {
                            found,
                            value: Bytes::from_static(value),
                            expires_at_unix_ms: expiry,
                        })
                    }
                    Some(invocation_request::Operation::Put(put)) => {
                        assert_eq!(put.key.as_ref(), KEY_MUTATION);
                        assert_eq!(put.value.as_ref(), VALUE_A);
                        invocation_response::Result::Mutation(MutationResult { applied: true })
                    }
                    _ => panic!("expected GET or PUT"),
                };
                replies.push(ServerEnvelope {
                    generation: request.generation,
                    connection_generation: request.connection_generation,
                    correlation_id: request.correlation_id,
                    message: Some(server_envelope::Message::Invocation(InvocationResponse {
                        meta: Some(ResponseMeta::default()),
                        result: Some(result),
                    })),
                });
            }
            assert_ne!(replies[0].correlation_id, replies[1].correlation_id);
            let mut data = BytesMut::new();
            for reply in replies.iter().rev() {
                append_grpc(&mut data, reply);
            }
            write_frame(&mut stream, 0, 0, stream_id, &data).await;
        };
        let ((), value_a, value_b, miss, mutation) = tokio::join!(
            reply,
            client.get(Bytes::from_static(KEY_A), None),
            client.get(Bytes::from_static(KEY_B), None),
            client.get(Bytes::from_static(KEY_MISS), None),
            client.put(
                Bytes::from_static(KEY_MUTATION),
                Bytes::from_static(VALUE_A),
                None,
                None
            ),
        );
        for (result, expected, expiry) in
            [(value_a, VALUE_A, EXPIRY_A), (value_b, VALUE_B, EXPIRY_B)]
        {
            let result = result.unwrap().unwrap();
            assert_eq!(result.value, expected);
            assert_eq!(
                result.expires_at,
                Some(UNIX_EPOCH + Duration::from_millis(expiry))
            );
        }
        assert!(miss.unwrap().is_none());
        assert!(mutation.unwrap().applied);
        let metrics = adapter.quickack_metrics();
        let value_enabled = matches!(
            policy,
            GrpcQuickAckPolicy::Value | GrpcQuickAckPolicy::ValueAndWindowUpdate
        );
        let calls = if value_enabled { 3 } else { 0 };
        assert_eq!(metrics.value.attempts, calls);
        assert_eq!(metrics.value.successes, calls);
        assert_eq!(metrics.value.failures, 0);
        assert_eq!(metrics.value.unbound, 0);
        assert_eq!(
            metrics.value.skipped,
            if value_enabled || policy == GrpcQuickAckPolicy::Standard {
                0
            } else {
                3
            }
        );
        assert_eq!(metrics.window_update, Default::default());
        client.close();
    })
    .await
    .unwrap_or_else(|_| panic!("coalesced invocation exchange stalled with {policy:?}"));
}

#[tokio::test]
async fn linux_mtls_connector_requires_trusted_name_and_h2_negotiation() {
    for policy in [GrpcQuickAckPolicy::Standard, GrpcQuickAckPolicy::Disabled] {
        for peer in [
            Peer::WrongName,
            Peer::WrongCa,
            Peer::WrongClientCa,
            Peer::NoH2,
        ] {
            timeout(Duration::from_secs(8), async {
                let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
                let (tls, adapter) = endpoints(listener.local_addr().unwrap().port(), peer);
                let adapter = adapter.with_quickack_policy(policy);
                let server = async {
                    let (tcp, _) = listener.accept().await.unwrap();
                    if let Ok(mut stream) = tls.accept(tcp).await {
                        assert!(peer == Peer::NoH2);
                        let mut byte = [0; 1];
                        assert!(!matches!(stream.read(&mut byte).await, Ok(1)));
                    }
                };
                let config = ClientConfig::new("ack-check", "tenant-a");
                let ((), connection) = tokio::join!(server, adapter.connect(&config));
                assert!(connection.is_err());
                assert_eq!(adapter.quickack_metrics(), Default::default());
            })
            .await
            .unwrap_or_else(|_| panic!("invalid peer was not rejected promptly with {policy:?}"));
        }
    }
}
