use super::*;
use hydracache::{ConsumerIsolation, NamespaceQuota, Tenant, TenantRoster};
use hydracache_client_transport_axum::{
    ClientBackendFuture, ClientDataBackend, VerifiedClientRequest,
};
use std::sync::Mutex;

#[derive(Debug)]
struct ObservedPut {
    identity: ClientIdentity,
    envelope: ClientRequestEnvelope,
    deadline: Option<Instant>,
}

#[derive(Debug, Default)]
struct RecordingBackend(Mutex<Vec<ObservedPut>>);

impl ClientDataBackend for RecordingBackend {
    fn execute<'a>(&'a self, request: VerifiedClientRequest<'a>) -> ClientBackendFuture<'a> {
        Box::pin(async move {
            self.0.lock().unwrap().push(ObservedPut {
                identity: request.identity().clone(),
                deadline: request.transport_deadline(),
                envelope: request.into_envelope(),
            });
            Ok(ClientResponse::Stored)
        })
    }
}

fn put(meta: RequestMeta) -> InvocationRequest {
    InvocationRequest {
        meta: Some(meta),
        operation: Some(Operation::Put(PutRequest {
            key: Bytes::from_static(b"\xff\x00"),
            value: Bytes::from_static(b"value"),
            ttl_ms: 0,
        })),
    }
}

fn normalized_put(correlation: u64) -> ClientRequestEnvelope {
    ClientRequestEnvelope::new(
        correlation.to_string(),
        ClientRequest::Put {
            ns: Namespace::new("hc2").unwrap(),
            key: StructuredKey::new(vec!["ff00".to_owned()]).unwrap(),
            value: b"value".to_vec(),
            ttl_ms: None,
            dimensions: Vec::new(),
        },
    )
}

fn assert_applied(response: InvocationResponse) {
    assert!(matches!(
        response.result,
        Some(invocation_response::Result::Mutation(MutationResult {
            applied: true
        }))
    ));
}

fn assert_refused(response: InvocationResponse, expected: StableErrorCode) {
    assert!(response.result.is_none());
    assert_eq!(response.meta.unwrap().error, expected as i32);
}

#[tokio::test]
async fn plan008_point_put_drops_topology_epoch_and_preserves_scoped_id_at_handler() {
    let fixture = Fixture::new(0).await;
    let mut service = fixture.service.clone();
    let backend = Arc::new(RecordingBackend::default());
    service.state = Arc::new(
        ClientSurfaceDispatcher::from_backend(Default::default(), backend.clone()).unwrap(),
    );
    let principal = &service.member.as_ref().unwrap().principal;
    let identity = ClientIdentity::new(principal.as_str(), "tenant").unwrap();
    let known = service.topology_epoch();
    assert!(known > 1, "fixture needs a nonzero stale epoch");
    let stale = known - 1;
    let current_id = format!("w10e:{known}:current");
    let stale_id = format!("w10e:{stale}:stale");
    let mut correlation = 0;

    // The SDK advertises its topology epoch in RequestMeta. An issued ID carries its
    // own epoch to the handler, even when it differs from the advertised epoch.
    for epoch in [0, known, stale] {
        for (id, expected_id) in [
            (b"".as_slice(), None),
            (current_id.as_bytes(), Some(current_id.as_str())),
            (stale_id.as_bytes(), Some(stale_id.as_str())),
            (b"w10e:0:nonce", Some("773130653a303a6e6f6e6365")),
            (b"\xff\x00", Some("ff00")),
        ] {
            correlation += 1;
            let response = dispatch_invocation_async(
                &service,
                principal,
                correlation,
                put(RequestMeta {
                    topology_epoch: epoch,
                    idempotency_key: Bytes::copy_from_slice(id),
                    tenant: "tenant".to_owned(),
                    ..Default::default()
                }),
            )
            .await;
            assert_applied(response);
            let observed = std::mem::take(&mut *backend.0.lock().unwrap());
            let [observed] = observed.as_slice() else {
                panic!("expected one handler call for topology epoch {epoch} and ID {id:?}");
            };
            let mut expected = normalized_put(correlation);
            expected.idempotency_key = expected_id.map(str::to_owned);
            assert_eq!(observed.identity, identity);
            assert_eq!(observed.envelope, expected, "topology epoch {epoch}");
            assert_eq!(observed.deadline, None);
        }
    }
}

#[tokio::test]
async fn plan008_point_put_binds_peer_and_original_deadline_before_handler() {
    let backend = Arc::new(RecordingBackend::default());
    let roster = TenantRoster::new(vec![Tenant::new("tenant")
        .unwrap()
        .allow_client("allowed-peer")
        .namespace("hc2", NamespaceQuota::new(1024, 8))])
    .unwrap();
    let dispatcher = Arc::new(
        ClientSurfaceDispatcher::from_backend_with_isolation(
            Default::default(),
            ConsumerIsolation::new(roster, Default::default()),
            backend.clone(),
        )
        .unwrap(),
    );
    let service = Hc2ClientPlaneService::from_dispatcher(dispatcher, "plan008");
    let started = Instant::now();
    let original_timeout = Duration::from_secs(30);
    let deadline_unix_ms = unix_time_ms() + 30_000;
    let meta = RequestMeta {
        tenant: "tenant".to_owned(),
        topology_epoch: 3,
        deadline_unix_ms,
        idempotency_key: Bytes::from_static(b"w10e:3:nonce"),
    };

    let response = dispatch_invocation_async(&service, "allowed-peer", 1, put(meta.clone())).await;
    let remaining = Duration::from_millis(deadline_unix_ms.saturating_sub(unix_time_ms()));
    let finished = Instant::now();
    assert_applied(response);

    assert_refused(
        dispatch_invocation_async(&service, "other-peer", 2, put(meta.clone())).await,
        StableErrorCode::StableErrorUnauthorized,
    );
    assert_refused(
        dispatch_invocation_async(
            &service,
            "allowed-peer",
            3,
            put(RequestMeta {
                tenant: "other-tenant".to_owned(),
                ..meta.clone()
            }),
        )
        .await,
        StableErrorCode::StableErrorUnauthorized,
    );
    let expired = RequestMeta {
        deadline_unix_ms: 1,
        ..meta
    };
    assert_refused(
        dispatch_invocation_async(&service, "allowed-peer", 4, put(expired.clone())).await,
        StableErrorCode::StableErrorDeadlineExceeded,
    );
    let identity = ClientIdentity::new("allowed-peer", "tenant").unwrap();
    // execute_invocation must still reject expiry after the ingress check has run.
    assert_refused(
        execute_invocation(
            &service,
            5,
            expired.clone(),
            identity.clone(),
            put(expired).operation.unwrap(),
        )
        .await,
        StableErrorCode::StableErrorDeadlineExceeded,
    );

    let observed = backend.0.lock().unwrap();
    let [observed] = observed.as_slice() else {
        panic!("only the authorized, unexpired request should reach the handler");
    };
    assert_eq!(observed.identity, identity);
    assert_eq!(
        observed.envelope,
        normalized_put(1)
            .with_deadline_ms(deadline_unix_ms)
            .with_idempotency_key("773130653a333a6e6f6e6365")
    );
    let monotonic_deadline = observed.deadline.expect("missing transport deadline");
    assert!(monotonic_deadline >= started + remaining);
    assert!(monotonic_deadline <= finished + original_timeout);
}
