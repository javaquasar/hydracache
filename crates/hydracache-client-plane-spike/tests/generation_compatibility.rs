use std::collections::BTreeMap;

use hydracache_client_plane_spike::contract::PreservedMessage;
use prost::Message;

mod wire {
    tonic::include_proto!("hydracache.client.v2alpha");
}

use wire::{client_envelope, invocation_request, invocation_response, server_envelope};

const VECTORS: &str = include_str!("fixtures/hc2_generations_5_6.tsv");
const UNKNOWN_FIELD: &[u8] = &[0xfa, 0x03, 0x03, b'n', b'e', b'w'];

fn from_hex(hex: &str) -> Vec<u8> {
    assert_eq!(hex.len() % 2, 0);
    hex.as_bytes()
        .chunks_exact(2)
        .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap())
        .collect()
}

fn vectors() -> BTreeMap<&'static str, [Vec<u8>; 2]> {
    let rows = VECTORS
        .lines()
        .filter(|line| !line.starts_with('#'))
        .map(|line| {
            let fields: Vec<_> = line.split('\t').collect();
            let [id, old, current] = fields.as_slice() else {
                panic!("malformed HC/2 fixture {line}");
            };
            (*id, [from_hex(old), from_hex(current)])
        })
        .collect::<BTreeMap<_, _>>();
    assert_eq!(
        rows.keys().copied().collect::<Vec<_>>(),
        [
            "ack",
            "error",
            "event",
            "handshake",
            "request",
            "response",
            "session"
        ]
    );
    rows
}

fn verify<M: Message + Default + PartialEq + std::fmt::Debug>(bytes: &[u8], expected: M) {
    let parsed = M::decode(bytes).unwrap();
    assert_eq!(parsed, expected);
    assert_eq!(
        M::decode(parsed.encode_to_vec().as_slice()).unwrap(),
        expected
    );
    assert!(M::decode(&bytes[..bytes.len() - 1]).is_err());
}

#[test]
fn both_generations_decode_the_same_data_error_event_and_session_semantics() {
    let rows = vectors();
    let capabilities = vec![
        wire::Capability::Data.into(),
        wire::Capability::FencedSessions.into(),
    ];
    for (column, generation) in [5, 6].into_iter().enumerate() {
        let client = |message| wire::ClientEnvelope {
            generation,
            connection_generation: 7,
            correlation_id: 9,
            message: Some(message),
        };
        let server = |correlation_id, message| wire::ServerEnvelope {
            generation,
            connection_generation: 7,
            correlation_id,
            message: Some(message),
        };
        verify(
            &rows["handshake"][column],
            client(client_envelope::Message::Handshake(wire::Handshake {
                generation,
                client_id: "k9-client".into(),
                requested: capabilities.clone(),
                connection_generation: 7,
            })),
        );
        verify(
            &rows["ack"][column],
            server(
                9,
                server_envelope::Message::Handshake(wire::HandshakeAck {
                    generation,
                    cluster_id: "k9-cluster".into(),
                    accepted: capabilities.clone(),
                    topology_epoch: 12,
                    connection_generation: 7,
                    minimum_generation: if generation == 6 { 5 } else { 0 },
                    preferred_generation: if generation == 6 { 6 } else { 0 },
                    negotiated_generation_deprecated: false,
                }),
            ),
        );
        verify(
            &rows["request"][column],
            client(client_envelope::Message::Invocation(
                wire::InvocationRequest {
                    meta: Some(wire::RequestMeta {
                        deadline_unix_ms: 987_654_321,
                        idempotency_key: b"id\x00".as_slice().into(),
                        tenant: "orders".into(),
                        topology_epoch: 12,
                    }),
                    operation: Some(invocation_request::Operation::Put(wire::PutRequest {
                        key: b"\x00key\xff".as_slice().into(),
                        value: b"\x80value".as_slice().into(),
                        ttl_ms: 750,
                    })),
                },
            )),
        );
        verify(
            &rows["response"][column],
            server(
                9,
                server_envelope::Message::Invocation(wire::InvocationResponse {
                    meta: Some(wire::ResponseMeta {
                        retry: wire::RetryDirective::Never.into(),
                        topology_epoch: 12,
                        ..Default::default()
                    }),
                    result: Some(invocation_response::Result::Mutation(
                        wire::MutationResult { applied: true },
                    )),
                }),
            ),
        );
        verify(
            &rows["error"][column],
            server(
                9,
                server_envelope::Message::Invocation(wire::InvocationResponse {
                    meta: Some(wire::ResponseMeta {
                        error: wire::StableErrorCode::StableErrorUnavailable.into(),
                        retry: wire::RetryDirective::ReconnectIdempotent.into(),
                        safe_detail: "retry".into(),
                        topology_epoch: 12,
                    }),
                    result: None,
                }),
            ),
        );
        verify(
            &rows["event"][column],
            server(
                0,
                server_envelope::Message::Event(wire::CacheEvent {
                    subscription_id: 21,
                    watermark: 34,
                    key: b"\x00key\xff".as_slice().into(),
                    removed: true,
                    ..Default::default()
                }),
            ),
        );
        verify(
            &rows["session"][column],
            server(
                9,
                server_envelope::Message::SessionHeartbeat(wire::SessionHeartbeat {
                    session_id: b"\x00session".as_slice().into(),
                    fence: 42,
                }),
            ),
        );
    }
}

// Projection of the handshake used by the H18 vectors. Generation 5 (539d74e7)
// reserved HandshakeAck fields 6 through 15.
#[derive(Clone, PartialEq, Message)]
struct LegacyHandshakeAck {
    #[prost(uint32, tag = "1")]
    generation: u32,
    #[prost(string, tag = "2")]
    cluster_id: String,
    #[prost(int32, repeated, packed = "true", tag = "3")]
    accepted: Vec<i32>,
    #[prost(uint64, tag = "4")]
    topology_epoch: u64,
    #[prost(uint64, tag = "5")]
    connection_generation: u64,
}

#[derive(Clone, PartialEq, Message)]
struct LegacyHandshakeResponse {
    #[prost(uint32, tag = "1")]
    generation: u32,
    #[prost(uint64, tag = "2")]
    connection_generation: u64,
    #[prost(uint64, tag = "3")]
    correlation_id: u64,
    #[prost(message, optional, tag = "16")]
    handshake: Option<LegacyHandshakeAck>,
}

#[test]
fn legacy_reader_preserves_new_policy_fields_through_the_h18_relay_path() {
    let [old, current] = &vectors()["ack"];
    let legacy = LegacyHandshakeResponse::decode(old.as_slice()).unwrap();
    let mut legacy_current = legacy.clone();
    legacy_current.generation = 6;
    legacy_current.handshake.as_mut().unwrap().generation = 6;
    assert_eq!(
        LegacyHandshakeResponse::decode(current.as_slice()).unwrap(),
        legacy_current
    );

    let mut downgrade = wire::ServerEnvelope::decode(current.as_slice()).unwrap();
    downgrade.generation = 5;
    let Some(server_envelope::Message::Handshake(ack)) = &mut downgrade.message else {
        panic!("missing handshake acknowledgement");
    };
    ack.generation = 5;
    ack.negotiated_generation_deprecated = true;
    let mut bytes = downgrade.encode_to_vec();
    bytes.extend_from_slice(UNKNOWN_FIELD);

    let preserved = PreservedMessage::<LegacyHandshakeResponse>::decode(&bytes).unwrap();
    assert_eq!(*preserved.value(), legacy);
    let forwarded = preserved.encode_preserving_unknown_fields().unwrap();
    assert_eq!(forwarded, bytes);
    assert_eq!(
        wire::ServerEnvelope::decode(forwarded.as_slice()).unwrap(),
        downgrade
    );
}
