use super::*;

const LEGACY_ID: &str = "legacy-id";

fn assert_no_unconfirmed_successor(group: &Group, p: PartitionValuePrefix) {
    let owner = &group.fixture.owner;
    for replica in std::iter::once(owner).chain(&group.fixture.transport.replicas) {
        let journal = replica.journal.peek(p.partition).unwrap();
        assert!(journal.covers(Some(p)));
        assert!(journal.pending_retry(Some(p), p.epoch).is_none());
    }
}

async fn open_legacy(directory: &Path, value: Option<&[u8]>) -> Group {
    let mut group = Group::with_replicas(recovery::reopen_values(directory)).await;
    let owner = &group.fixture.owner;
    let partition = group.fixture.partition;
    let leader = group.cluster.node(1);
    let view = leader.partition_snapshot().unwrap();
    let mutation = Mutation {
        owner: owner.local.clone(),
        backups: owner.placement(&view, partition).unwrap().backups,
        previous: [0; 32],
        key: owner.scope.locate(b"key".to_vec()).unwrap().1,
        identity: Some(LEGACY_ID.to_owned()),
        record: next_record(partition, view.epoch, None, value.map(<[u8]>::to_vec)).unwrap(),
        expires_not_before_ms: None,
        decision: None,
        outcome_only: false,
    };
    assert_eq!(mutation.wire_version(), 1);
    let p = mutation.certificate();
    for replica in [&group.fixture.owner, &group.fixture.transport.replicas[0]] {
        let InstallResult::Pending(pending) = replica
            .journal
            .install(None, mutation.clone(), true)
            .unwrap()
        else {
            unreachable!()
        };
        pending.flush().unwrap();
    }
    leader.propose_value_prefix(p).unwrap();
    group
        .cluster
        .drain_until_idle(leader.take_outbound_messages());
    group.cluster.tick_node(1);
    assert_eq!(prefix(&group), Some(p));
    let key = same_partition_key(&group);
    write(
        &mut group,
        ClientRequestEnvelope::new("materialize", put_key(key, b"other")),
    )
    .await
    .unwrap();
    let (cluster, unrelated) = recovery::detach(group);
    Group::attach(
        cluster,
        partition,
        unrelated,
        recovery::reopen_values(directory),
    )
}

#[derive(Clone, Copy)]
enum Condition {
    Cas,
    IfAbsent,
    IfPresent,
    RemoveIf,
    CompareInvalidate,
}

async fn rejects_legacy_condition(condition: Condition, predecessor: bool) {
    let directory = tempfile::tempdir().unwrap();
    let deletion = matches!(
        condition,
        Condition::RemoveIf | Condition::CompareInvalidate
    );
    let mut group = open_legacy(
        directory.path(),
        (!deletion).then_some(b"second".as_slice()),
    )
    .await;
    let (ns, key) = parts();
    let absent = matches!(condition, Condition::IfAbsent);
    let seed = if absent {
        ClientRequest::Invalidate {
            ns: ns.clone(),
            key: key.clone(),
        }
    } else {
        put(b"new-current")
    };
    let seed = ClientRequestEnvelope::new("current", seed);
    let p = if predecessor {
        cancel(&mut group, CancelAt::Ack, seed)
            .await
            .mutation
            .certificate()
    } else {
        write(&mut group, seed).await.unwrap();
        prefix(&group).unwrap()
    };
    let request = match condition {
        Condition::Cas => cas(b"new-current"),
        Condition::IfAbsent | Condition::IfPresent => ClientRequest::ConditionalPut {
            ns,
            key,
            value: b"second".to_vec(),
            ttl_ms: None,
            condition: if absent {
                ConditionalPutCondition::IfAbsent
            } else {
                ConditionalPutCondition::IfPresentValue(b"new-current".to_vec())
            },
        },
        Condition::RemoveIf => ClientRequest::RemoveIfValue {
            ns,
            key,
            expected: b"new-current".to_vec(),
            level: LockConsistency::Quorum,
        },
        Condition::CompareInvalidate => ClientRequest::CompareValueAndInvalidate {
            ns,
            key,
            expected_value: b"new-current".to_vec(),
        },
    };
    let result = write(
        &mut group,
        ClientRequestEnvelope::new("condition", request).with_idempotency_key(LEGACY_ID),
    )
    .await;
    assert_eq!(prefix(&group), Some(p));
    assert_no_unconfirmed_successor(&group, p);
    let current = (!absent).then_some(b"new-current".as_slice());
    get(&mut group, parts().1, current, p.version).await;
    if let Some(value) = current {
        assert_event(&group, p, p, &parts().1, value);
    }
    assert_eq!(result, Err(identity_conflict()));
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_cas_after_predecessor_conflicts() {
    rejects_legacy_condition(Condition::Cas, true).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_cas_without_predecessor_conflicts() {
    rejects_legacy_condition(Condition::Cas, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_if_absent_conflicts() {
    rejects_legacy_condition(Condition::IfAbsent, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_if_present_conflicts() {
    rejects_legacy_condition(Condition::IfPresent, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_remove_if_conflicts() {
    rejects_legacy_condition(Condition::RemoveIf, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_compare_invalidate_conflicts() {
    rejects_legacy_condition(Condition::CompareInvalidate, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_unconditional_replays() {
    for deletion in [false, true] {
        for predecessor in [false, true] {
            let directory = tempfile::tempdir().unwrap();
            let value = (!deletion).then_some(b"second".as_slice());
            let mut group = open_legacy(directory.path(), value).await;
            let (p, current) = if predecessor {
                let a = ClientRequestEnvelope::new("a", put(b"new-current"));
                let mutation = cancel(&mut group, CancelAt::Ack, a).await.mutation;
                (mutation.certificate(), Some(b"new-current".as_slice()))
            } else {
                (prefix(&group).unwrap(), value)
            };
            let (ns, key) = parts();
            let request = value.map_or(ClientRequest::Invalidate { ns, key }, put);
            let expected = if deletion {
                ClientResponse::Invalidated
            } else {
                ClientResponse::Stored
            };
            assert_eq!(
                write(
                    &mut group,
                    ClientRequestEnvelope::new("replay", request).with_idempotency_key(LEGACY_ID)
                )
                .await,
                Ok((expected, None))
            );
            assert_eq!(prefix(&group), Some(p));
            assert_no_unconfirmed_successor(&group, p);
            get(&mut group, parts().1, current, p.version).await;
        }
    }
}

async fn replay_deadline_after_predecessor(value: Option<&[u8]>, response: ClientResponse) {
    use crate::imap_value_plane::pending::test_point::{Point, AT};

    let mut observed = Vec::new();
    for offset in [-1, 0, 1] {
        let directory = tempfile::tempdir().unwrap();
        let mut group = open_legacy(directory.path(), value).await;
        let a = ClientRequestEnvelope::new("a", put(b"new-current"));
        let p = cancel(&mut group, CancelAt::Ack, a)
            .await
            .mutation
            .certificate();
        let (ns, key) = parts();
        let request = value.map_or(ClientRequest::Invalidate { ns, key }, put);
        let b = ClientRequestEnvelope::new("replay", request).with_idempotency_key(LEGACY_ID);
        let deadline = Instant::now() + WRITE_WAIT;
        let target = deadline::at_deadline(deadline, offset);
        let reached = std::rc::Rc::new(std::cell::Cell::new(false));
        let flag = reached.clone();
        let attempt = AT.scope(
            Box::new(move |point| {
                if point == Point::ReplaySuccessor {
                    assert!(!flag.replace(true));
                    deadline::advance_in_sync(target);
                }
            }),
            group
                .backend
                .write_at_proven("tenant", &b, 1024, deadline, None),
        );
        let result = drive(
            &mut group.cluster,
            &mut group.messages,
            std::pin::pin!(attempt),
        )
        .await;
        assert!(reached.get(), "D{offset:+}ms");
        assert_eq!(prefix(&group), Some(p));
        assert_no_unconfirmed_successor(&group, p);
        eprintln!("Legacy {response:?} D{offset:+}ms B={result:?}, no Q on either copy");
        observed.push((offset, result));
    }
    for (offset, result) in observed {
        let expected = if offset < 0 {
            Ok((response.clone(), None))
        } else {
            Err(before_apply())
        };
        assert_eq!(result, expected, "D{offset:+}ms");
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_put_replay_after_predecessor_deadline() {
    replay_deadline_after_predecessor(Some(b"second"), ClientResponse::Stored).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_delete_replay_after_predecessor_deadline() {
    replay_deadline_after_predecessor(None, ClientResponse::Invalidated).await;
}
