//! Cross the local owner budget inside the real HC/2 dispatcher.
use super::*;

async fn dispatch(f: &Fixture, id: u64, value: Option<&'static [u8]>) -> InvocationResponse {
    let Some(Input::Invocation(mut invocation)) = invoke(id, A, value).message else {
        unreachable!()
    };
    invocation.meta.as_mut().unwrap().deadline_unix_ms = unix_time_ms() + 4000;
    let principal = &f.service.member.as_ref().unwrap().principal;
    dispatch_invocation_async(&f.service, principal, id, invocation).await
}

fn assert_stored(response: InvocationResponse) {
    assert!(
        matches!(
            response.result,
            Some(ResultKind::Mutation(MutationResult { applied: true }))
        ),
        "{response:?}"
    );
}

#[tokio::test(start_paused = true)]
async fn plan010_hc2_ready_prefix_when_owner_is_polled_at_its_deadline() {
    // Characterization of current behavior, not an acceptance rule for late ACKs.
    for (delay_ms, ready) in [(1999, true), (2000, true), (2001, true), (2000, false)] {
        let f = Fixture::with_mode(false, 0).await;
        assert_stored(dispatch(&f, 1, Some(b"seed")).await);
        let (mut proposed, release) = f.owner.pause_put_reply();
        let start = tokio::time::Instant::now();
        let write = dispatch(&f, 2, Some(b"two"));
        tokio::pin!(write);
        let prefix = tokio::select! {
            result = &mut write => panic!("early result {result:?}"),
            result = &mut proposed => result.unwrap(),
        };
        assert_eq!(prefix.version, 2);
        let applied = f.raft.partition_snapshot().unwrap();
        assert_eq!(applied.value_prefixes[&partition(A)], prefix);
        assert_eq!(start, tokio::time::Instant::now());
        // Pause the whole dispatch future, including its timeout. Release it
        // only after the clock reaches the selected instant.
        tokio::time::advance(Duration::from_millis(delay_ms)).await;
        if ready {
            release.send(()).unwrap();
            assert_stored(write.await);
        } else {
            // Same installed value. Leave the writer pending on the exact
            // boundary so only its owner timeout can complete the operation.
            let denied = write.await;
            assert!(denied.result.is_none());
            assert_eq!(
                denied.meta.unwrap().error,
                StableErrorCode::StableErrorUnavailable as i32
            );
            assert!(release.send(()).is_err());
        }
        assert_eq!(start.elapsed(), Duration::from_millis(delay_ms));
        let reply = dispatch(&f, 3, None).await;
        let Some(ResultKind::Value(value)) = reply.result else {
            panic!("missing GET reply {reply:?}")
        };
        assert!(value.found);
        assert_eq!(value.value.as_ref(), b"two");
        assert_eq!(f.owner.owner_applies(), 2);
        assert_eq!(f.backup.replica.replica_applies(), 2);
        assert_eq!(
            f.raft.partition_snapshot().unwrap().value_prefixes[&partition(A)],
            prefix
        );
        eprintln!("PLAN010 hc2 stage=dispatch owner_ms=2000 resume_ms={delay_ms} ready={ready} applied={ready} get=2 copies=2");
    }
}
