//! Strict acknowledgement reader for a forwarded anonymous point PUT.

use std::fmt;
use std::marker::PhantomData;

use hydracache::{CacheError, CacheResult, ClusterNodeId};
use hydracache_client_protocol::{ClientErrorCode, ClientErrorEnvelope, ClientResponse};
use hydracache_cluster_transport_axum::ClusterRoute;
use serde::de::{IntoDeserializer, MapAccess, Visitor};
use serde::{Deserialize, Deserializer};

use super::OwnerReply;

// Derived struct deserializers also accept positional arrays. Require the
// actual object form at every level of the ACK.
struct Object<T>(T);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Object<T> {
    fn deserialize<D: Deserializer<'de>>(input: D) -> Result<Self, D::Error> {
        struct ObjectVisitor<T>(PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for ObjectVisitor<T> {
            type Value = Object<T>;

            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("an acknowledgement object")
            }

            fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<Self::Value, A::Error> {
                T::deserialize(serde::de::value::MapAccessDeserializer::new(map)).map(Object)
            }
        }
        input.deserialize_map(ObjectVisitor(PhantomData))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Ack {
    #[serde(deserialize_with = "string_variant")]
    route: ClusterRoute,
    handled_by: String,
    payload_len: usize,
    application: Object<Application>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Application {
    fingerprint: [u8; 32],
    outcome: Object<Outcome>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
enum Outcome {
    Ok(String),
    Err(Object<Refusal>),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Refusal {
    #[serde(deserialize_with = "string_variant")]
    code: ClientErrorCode,
    retryable: bool,
    #[serde(deserialize_with = "required_nullable")]
    retry_after_ms: Option<u64>,
    message: String,
}

fn string_variant<'de, D: Deserializer<'de>, T: Deserialize<'de>>(input: D) -> Result<T, D::Error> {
    T::deserialize(String::deserialize(input)?.into_deserializer())
}

fn required_nullable<'de, D: Deserializer<'de>>(input: D) -> Result<Option<u64>, D::Error> {
    Option::deserialize(input)
}

pub(crate) fn decode(bytes: &[u8], target: &ClusterNodeId, len: usize) -> CacheResult<OwnerReply> {
    let invalid = || CacheError::Decode("invalid W10c PUT acknowledgement".into());
    let Object(ack) = serde_json::from_slice::<Object<Ack>>(bytes).map_err(|_| invalid())?;
    if ack.route != ClusterRoute::Replicate
        || ack.handled_by != target.as_str()
        || ack.payload_len != len
    {
        return Err(invalid());
    }
    let Application {
        fingerprint,
        outcome: Object(outcome),
    } = ack.application.0;
    let outcome = match outcome {
        Outcome::Ok(value) if value == "stored" => Ok(ClientResponse::Stored),
        Outcome::Ok(_) => return Err(invalid()),
        Outcome::Err(Object(error)) => Err(ClientErrorEnvelope {
            code: error.code,
            retryable: error.retryable,
            retry_after_ms: error.retry_after_ms,
            message: error.message,
        }),
    };
    Ok(OwnerReply {
        fingerprint,
        outcome,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ack(outcome: &str) -> String {
        let fingerprint = serde_json::to_string(&[3_u8; 32]).unwrap();
        format!(
            r#"{{"route":"replicate","handled_by":"owner","payload_len":8,
                 "application":{{"fingerprint":{fingerprint},"outcome":{outcome}}}}}"#
        )
    }

    const REFUSAL: &str = r#"{"Err":{"code":"backend_unavailable","retryable":false,"retry_after_ms":null,"message":"imap_owner_not_started_v1 18"}}"#;

    fn object_variant(bytes: &str, field: &str, variant: &str) -> String {
        let canonical = format!(r#""{field}":"{variant}""#);
        assert!(bytes.contains(&canonical));
        bytes.replace(&canonical, &format!(r#""{field}":{{"{variant}":null}}"#))
    }

    fn read(bytes: &str) -> CacheResult<OwnerReply> {
        decode(bytes.as_bytes(), &ClusterNodeId::new("owner"), 8)
    }

    #[test]
    fn plan027_b33c_duplicate_ack_fields() {
        let reply = ack(REFUSAL);
        assert!(read(&reply).is_ok());
        for (field, duplicate) in [
            (r#""route":"replicate""#, r#""route":"replicate""#),
            (r#""handled_by":"owner""#, r#""handled_by":"other""#),
            (r#""payload_len":8"#, r#""payload_len":9"#),
            (r#""application":"#, r#""application":null"#),
            (r#""fingerprint":"#, r#""fingerprint":[]"#),
            (r#""outcome":"#, r#""outcome":{"Ok":"stored"}"#),
            (r#""retryable":false"#, r#""retryable":true"#),
            (r#""retry_after_ms":null"#, r#""retry_after_ms":0"#),
            (
                r#""code":"backend_unavailable""#,
                r#""code":"unauthorized""#,
            ),
            (r#""message":"#, r#""message":"ordinary refusal""#),
            (r#""Err":"#, r#""Ok":"stored""#),
        ] {
            let bad = reply.replace(field, &format!("{duplicate},{field}"));
            assert!(read(&bad).is_err(), "{bad}");
        }
        let bad = reply.replace(
            r#""retryable":false"#,
            r#""retryable":false,"retryable":true"#,
        );
        assert!(read(&bad).is_err(), "{bad}");
        for bad in [
            reply.replace(r#""retry_after_ms":null,"#, ""),
            reply.replace(
                r#""retryable":false"#,
                r#""retryable":false,"unknown":null"#,
            ),
            format!("{reply} {{}}"),
            ack(r#"{"Ok":"invalidated"}"#),
            ack(r#"["stored"]"#),
            ack(r#"{"Err":["backend_unavailable",false,null,"imap_owner_not_started_v1 18"]}"#),
        ] {
            assert!(read(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn plan027_b33c_ack_rejects_object_variants() {
        for (outcome, field, variant) in [
            (REFUSAL, "route", "replicate"),
            (REFUSAL, "code", "backend_unavailable"),
            (r#"{"Ok":"stored"}"#, "route", "replicate"),
        ] {
            let bad = object_variant(&ack(outcome), field, variant);
            assert!(matches!(read(&bad), Err(CacheError::Decode(_))), "{bad}");
        }
    }

    #[test]
    fn plan027_b33c_ack_v1_compatibility() {
        use hydracache_cluster_transport_axum::ClusterMessageAck;

        for outcome in [
            r#"{"Ok":"stored"}"#,
            REFUSAL,
            r#"{"Err":{"code":"backend_unavailable","retryable":true,"retry_after_ms":null,"message":"IMap owner read authority is unavailable"}}"#,
        ] {
            let bytes = ack(outcome);
            let old_ack = serde_json::from_str::<ClusterMessageAck>(&bytes).unwrap();
            let old: OwnerReply = serde_json::from_value(old_ack.application.unwrap()).unwrap();
            let new = read(&bytes).unwrap();
            assert_eq!(old.fingerprint, new.fingerprint);
            assert_eq!(old.outcome, new.outcome);
        }
    }
}
