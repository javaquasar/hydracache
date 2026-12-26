//! Cross the local owner budget inside the real HC/2 dispatcher.
use super::*;

async fn dispatch(f: &Fixture, id: u64, value: Option<&'static [u8]>) -> InvocationResponse {
    dispatch_budget(f, id, value, 4000).await
}

async fn dispatch_budget(
    f: &Fixture,
    id: u64,
    value: Option<&'static [u8]>,
    budget: u64,
) -> InvocationResponse {
    let Some(Input::Invocation(mut invocation)) = invoke(id, A, value).message else {
        unreachable!()
    };
    invocation.meta.as_mut().unwrap().deadline_unix_ms = unix_time_ms() + budget;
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
        check_dispatch(false, 4000, delay_ms - 2000, ready).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan011_strict_decision_at_owner_and_client_deadlines() {
    for budget in [4000, 500] {
        for (offset, ready) in [(-1, true), (0, true), (1, true), (0, false)] {
            if budget == 500 {
                check_dispatch(false, budget, offset, ready).await;
            }
            check_dispatch(true, budget, offset, ready).await;
        }
    }
}

async fn check_dispatch(strict: bool, budget: u64, offset: i32, ready: bool) {
    use crate::imap_value_plane::STRICT_PUT;
    let f = Fixture::with_mode(false, 0).await;
    assert_stored(dispatch(&f, 1, Some(b"seed")).await);
    let (mut proposed, release) = f.owner.pause_put_reply();
    let start = tokio::time::Instant::now();
    let seen = std::sync::Arc::new(std::sync::OnceLock::new());
    let write = async {
        let attempt = dispatch_budget(&f, 2, Some(b"two"), budget);
        STRICT_PUT.scope((strict, seen.clone()), attempt).await
    };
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
    let owner_ms = {
        let ms = (*seen.get().unwrap() - start).as_millis() as u64;
        if budget == 4000 {
            assert_eq!(ms, 2000);
        } else {
            assert!((2..=budget).contains(&ms));
        }
        ms
    };
    let delay_ms = owner_ms.checked_add_signed(offset.into()).unwrap();
    tokio::time::advance(Duration::from_millis(delay_ms)).await;
    let mut release = Some(release);
    if ready {
        release.take().unwrap().send(()).unwrap();
    }
    let success = ready && (!strict || offset < 0);
    if success {
        assert_stored(write.await);
    } else {
        let denied = write.await;
        if let Some(release) = release {
            assert!(release.send(()).is_err());
        }
        assert!(denied.result.is_none());
        let meta = denied.meta.unwrap();
        assert_eq!(meta.error, StableErrorCode::StableErrorUnavailable as i32);
        assert_eq!(
            meta.retry,
            hydracache_client_hc2::wire::RetryDirective::Never as i32
        );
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
    let history: &[&[u8]] = &[b"seed", b"two"];
    assert_eq!(
        f.owner.assert_put_history(prefix, history),
        f.backup.replica.assert_put_history(prefix, history)
    );
    eprintln!("{} hc2 stage=dispatch owner_ms={owner_ms} resume_ms={delay_ms} ready={ready} applied={success} get=2 copies=2 strict={strict} budget={budget} offset={offset}", if budget==4000 && !strict {"PLAN010"} else {"PLAN011"});
}
