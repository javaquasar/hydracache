use std::future::{ready, Future};
use std::pin::pin;
use std::time::Duration;

use hydracache::{ClusterCandidate, ClusterControlPlane, ClusterGeneration, ClusterNodeId};
use hydracache_cluster_raft::{RaftReadIndexError, RaftWireMessage};
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use raft::eraftpb::MessageType;
use tokio::time::timeout;

#[cfg(feature = "od7-read-trace")]
#[path = "support/plan010_read.rs"]
mod plan010_read;

async fn assert_pending<T>(future: std::pin::Pin<&mut impl Future<Output = T>>) {
    tokio::select! {
        biased;
        _ = future => panic!("ReadIndex completed prematurely"),
        _ = ready(()) => {}
    }
}

#[tokio::test]
async fn follower_requires_its_own_current_leader_response_and_applied_metadata() {
    let mut cluster = RuntimeRaftCluster::three_node();
    let follower = cluster.node(2);
    assert!(matches!(
        follower.begin_read_index(),
        Err(RaftReadIndexError::Unavailable)
    ));
    cluster.campaign(1);
    let leader = cluster.node(1);

    let (first, first_messages) = follower.begin_read_index().unwrap();
    let (second, second_messages) = follower.begin_read_index().unwrap();
    let mut first = pin!(first.complete());
    let mut second = pin!(second.complete());
    assert_pending(first.as_mut()).await;

    // Commit a client record without delivering the entry to the reader.
    // Client membership leaves the placement epoch unchanged.
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .to(2)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Drop),
    );
    let epoch = follower.partition_snapshot().unwrap().epoch;
    let join = tokio::spawn({
        let leader = leader.clone();
        async move {
            leader
                .join_client(ClusterCandidate::client("reader-test"))
                .await
                .unwrap()
        }
    });
    timeout(Duration::from_secs(2), async {
        while !join.is_finished() {
            cluster.drain_until_idle(leader.take_outbound_messages());
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    join.await.unwrap();
    assert!(follower.snapshot().applied_index < leader.snapshot().commit_index);

    cluster.drain_until_idle(first_messages);
    let reply = cluster
        .delivered()
        .iter()
        .rev()
        .find(|message| {
            message.to == 2
                && message.decode().unwrap().get_msg_type() == MessageType::MsgReadIndexResp
        })
        .unwrap()
        .clone();
    assert_pending(first.as_mut()).await;
    assert_pending(second.as_mut()).await;

    // Even a matching context from a different peer or term cannot advance
    // the follower. A duplicate of the first proof cannot complete the second.
    let mut decoded = reply.decode().unwrap();
    decoded.entries = second_messages[0].decode().unwrap().entries;
    let term = decoded.term;
    decoded.from = 3;
    follower
        .step(RaftWireMessage::encode(&decoded).unwrap())
        .unwrap();
    decoded.from = 1;
    decoded.term = term + 1;
    follower
        .step(RaftWireMessage::encode(&decoded).unwrap())
        .unwrap();
    assert_eq!(follower.snapshot().term, term);
    assert_pending(second.as_mut()).await;

    filters.recover();
    cluster.drain_until_idle(leader.tick().unwrap());
    let proof = timeout(Duration::from_secs(2), first.as_mut())
        .await
        .unwrap()
        .unwrap();
    proof
        .with_snapshot(|snapshot, index| {
            assert_eq!(snapshot.epoch, epoch);
            assert!(snapshot.applied_index >= index.get());
            assert_eq!(index.get(), reply.decode().unwrap().index);
        })
        .unwrap();
    follower.step(reply).unwrap();
    assert_pending(second.as_mut()).await;
    cluster.drain_until_idle(second_messages);
    timeout(Duration::from_secs(2), second.as_mut())
        .await
        .unwrap()
        .unwrap()
        .with_snapshot(|_, _| ())
        .unwrap();
}

#[tokio::test]
async fn a_pending_follower_read_is_cancelled_when_placement_epoch_advances() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let leader = cluster.node(1);
    let follower = cluster.node(2);
    cluster.join_member(1, "departing").await.unwrap();
    let before = follower.partition_snapshot().unwrap();
    let voters = follower.voter_ids().unwrap();
    let (ready, messages) = follower.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    let proof = timeout(Duration::from_secs(2), ready.complete())
        .await
        .unwrap()
        .unwrap();

    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .to(2)
            .message_type(MessageType::MsgReadIndexResp)
            .action(RaftFilterAction::Hold),
    );
    let (pending, messages) = follower.begin_read_index().unwrap();
    let mut pending = pin!(pending.complete());
    cluster.drain_until_idle(messages);
    let held = filters.held();
    assert_eq!(held.len(), 1);
    let response = held[0].decode().unwrap();
    assert_eq!(response.term, before.term);
    assert_eq!(response.index, before.applied_index);
    assert_pending(pending.as_mut()).await;

    // Apply the departure on the requester while its real quorum reply is held.
    let departing = ClusterNodeId::from("departing");
    let mut leave = pin!(leader.leave(&departing, ClusterGeneration::new(1)));
    assert_pending(leave.as_mut()).await;
    cluster.drain_until_idle(leader.take_outbound_messages());
    timeout(Duration::from_secs(2), leave.as_mut())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    let after = follower.partition_snapshot().unwrap();
    assert!(after.epoch > before.epoch);
    assert_eq!(after.term, before.term);
    assert_eq!(cluster.leader_id(), Some(1));
    assert_eq!(follower.voter_ids().unwrap(), voters);
    assert!(matches!(
        proof.with_snapshot(|_, _| panic!("proof from an old epoch reached lookup")),
        Err(RaftReadIndexError::Unavailable)
    ));
    assert!(matches!(
        timeout(Duration::from_secs(2), pending.as_mut())
            .await
            .unwrap(),
        Err(RaftReadIndexError::Unavailable)
    ));

    filters.recover();
    let (fresh, messages) = follower.begin_read_index().unwrap();
    let mut fresh = pin!(fresh.complete());
    cluster.drain_until_idle(filters.release_held());
    assert_pending(fresh.as_mut()).await;
    cluster.drain_until_idle(messages);
    timeout(Duration::from_secs(2), fresh.as_mut())
        .await
        .unwrap()
        .unwrap()
        .with_snapshot(|snapshot, index| {
            assert_eq!(snapshot.epoch, after.epoch);
            assert!(index.get() >= after.applied_index);
            assert!(snapshot.applied_index >= index.get());
        })
        .unwrap();
}

#[tokio::test]
async fn isolated_leader_bounds_waiters_and_releases_cancelled_contexts() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let leader = cluster.node(1);
    let filters = cluster.filters();
    filters.isolate(1, [2, 3]);

    let mut pending = (0..256)
        .map(|_| {
            let (pending, messages) = leader.begin_read_index().unwrap();
            cluster.drain_until_idle(messages);
            pending
        })
        .collect::<Vec<_>>();
    assert!(matches!(
        leader.begin_read_index(),
        Err(RaftReadIndexError::Busy)
    ));
    {
        let mut cancelled = pin!(pending.pop().unwrap().complete());
        let term = leader.snapshot().term;
        // Missing quorum acknowledgements stall requests while authority stays valid.
        for _ in 0..10 {
            cluster.tick_node(1);
        }
        assert_eq!(leader.snapshot().term, term);
        assert_eq!(cluster.leader_id(), Some(1));
        assert_pending(cancelled.as_mut()).await;
    }
    // The in-flight future released both local and leader-side capacity.
    let (replacement, _) = leader.begin_read_index().unwrap();
    drop(replacement);
    drop(pending);
    let (fresh, messages) = leader.begin_read_index().unwrap();
    filters.recover();
    cluster.drain_until_idle(messages);
    let proof = timeout(Duration::from_secs(2), fresh.complete())
        .await
        .unwrap()
        .unwrap();
    proof
        .with_snapshot(|snapshot, index| assert!(snapshot.applied_index >= index.get()))
        .unwrap();
}

#[tokio::test(start_paused = true)]
async fn forwarded_reads_expire_at_the_leader_after_the_requester_cancels() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let leader = cluster.node(1);
    let follower = cluster.node(2);
    let filters = cluster.filters();
    for peer in [2, 3] {
        filters.add_filter(
            RaftPacketFilter::new()
                .from(peer)
                .to(1)
                .message_type(MessageType::MsgHeartbeatResponse)
                .action(RaftFilterAction::Drop),
        );
    }
    for _ in 0..256 {
        let (pending, messages) = follower.begin_read_index().unwrap();
        cluster.drain_until_idle(messages);
        drop(pending);
    }
    assert!(matches!(
        leader.begin_read_index(),
        Err(RaftReadIndexError::Busy)
    ));

    // No release message is required from the requester. A regular leader
    // tick expires the forwarded contexts even with no heartbeat replies.
    tokio::time::advance(Duration::from_secs(1)).await;
    cluster.drain_until_idle(leader.tick().unwrap());
    filters.recover();
    let (fresh, messages) = follower.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    timeout(Duration::from_secs(2), fresh.complete())
        .await
        .unwrap()
        .unwrap()
        .with_snapshot(|_, _| ())
        .unwrap();
}

#[tokio::test]
async fn read_indexes_cannot_cross_leadership_transition() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let leader = cluster.node(1);
    let (pending, messages) = leader.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    let proof = timeout(Duration::from_secs(2), pending.complete())
        .await
        .unwrap()
        .unwrap();
    let before = leader.partition_snapshot().unwrap();
    let (pending, _) = leader.begin_read_index().unwrap();
    let mut pending = pin!(pending.complete());
    assert_pending(pending.as_mut()).await;
    cluster.request_leadership_transfer(1, 2).unwrap();
    assert_eq!(cluster.leader_id(), Some(2));
    let after = leader.partition_snapshot().unwrap();
    assert!(after.term > before.term);
    assert_eq!(after.epoch, before.epoch);
    assert!(matches!(
        timeout(Duration::from_secs(2), pending.as_mut())
            .await
            .unwrap(),
        Err(RaftReadIndexError::Unavailable)
    ));
    assert!(matches!(
        proof.with_snapshot(|_, _| panic!("stale proof reached the lookup")),
        Err(RaftReadIndexError::Unavailable)
    ));
}

#[tokio::test]
async fn read_indexes_cannot_cross_a_voter_change_in_the_same_term() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let leader = cluster.node(1);
    let before = leader.partition_snapshot().unwrap();
    let (pending, messages) = leader.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    let proof = timeout(Duration::from_secs(2), pending.complete())
        .await
        .unwrap()
        .unwrap();
    let (pending, _) = leader.begin_read_index().unwrap();
    let mut pending = pin!(pending.complete());
    assert_pending(pending.as_mut()).await;
    cluster.drain_until_idle(leader.propose_remove_voter(3).unwrap());
    assert_eq!(leader.voter_ids().unwrap(), vec![1, 2]);
    let after = leader.partition_snapshot().unwrap();
    assert_eq!((before.term, before.epoch), (after.term, after.epoch));
    assert!(matches!(
        timeout(Duration::from_secs(2), pending.as_mut())
            .await
            .unwrap(),
        Err(RaftReadIndexError::Unavailable)
    ));
    assert!(matches!(
        proof.with_snapshot(|_, _| panic!("proof from the previous voter set reached lookup")),
        Err(RaftReadIndexError::Unavailable)
    ));
}

#[tokio::test]
async fn plan027_forwarded_read_cannot_complete_on_recounted_old_acks() {
    let mut cluster = RuntimeRaftCluster::with_voters([1, 2, 3, 4]);
    cluster.campaign(1);
    cluster.tick_node(1);
    let leader = cluster.node(1);
    let reader = cluster.node(2);
    let before = reader.partition_snapshot().unwrap();
    assert_eq!(
        before.applied_index,
        leader.partition_snapshot().unwrap().applied_index
    );

    let (old, requests) = reader.begin_read_index().unwrap();
    let [request] = requests.as_slice() else {
        panic!("expected one forwarded request");
    };
    let context = request.decode().unwrap().entries[0].data.clone();
    let mut old = pin!(old.complete());
    let heartbeats = leader.step(request.clone()).unwrap();
    let heartbeat = heartbeats
        .into_iter()
        .find(|wire| {
            let message = wire.decode().unwrap();
            message.to == 3
                && message.get_msg_type() == MessageType::MsgHeartbeat
                && message.context == context
        })
        .expect("context heartbeat to voter 3");
    let acks = cluster.node(3).step(heartbeat).unwrap();
    let ack = acks
        .into_iter()
        .find(|wire| {
            let message = wire.decode().unwrap();
            message.from == 3
                && message.get_msg_type() == MessageType::MsgHeartbeatResponse
                && message.context == context
        })
        .expect("real ACK from voter 3");
    assert!(!leader
        .step(ack)
        .unwrap()
        .iter()
        .any(|wire| { wire.decode().unwrap().get_msg_type() == MessageType::MsgReadIndexResp }));
    assert_pending(old.as_mut()).await;

    let filters = cluster.filters();
    for kind in [MessageType::MsgAppend, MessageType::MsgHeartbeat] {
        filters.add_filter(
            RaftPacketFilter::new()
                .from(1)
                .to(2)
                .message_type(kind)
                .action(RaftFilterAction::Drop),
        );
    }
    let start = cluster.delivered().len();
    cluster.propose_remove_voter(1, 4).unwrap();
    let voters = |runtime: &hydracache_cluster_raft::RaftMetadataRuntime| {
        let mut ids = runtime.voter_ids().unwrap();
        ids.sort_unstable();
        ids
    };
    assert_eq!(voters(&leader), vec![1, 2, 3]);
    assert_eq!(voters(&reader), vec![1, 2, 3, 4]);
    assert_eq!(
        reader.partition_snapshot().unwrap().applied_index,
        before.applied_index
    );
    let changed = leader.partition_snapshot().unwrap();
    assert_eq!(changed.term, before.term);
    assert_eq!(changed.epoch, before.epoch);
    assert_eq!(changed.applied_index, before.applied_index + 1);
    let recounted = cluster.delivered()[start..]
        .iter()
        .filter_map(|wire| {
            let message = wire.decode().unwrap();
            (message.get_msg_type() == MessageType::MsgReadIndexResp
                && message.to == 2
                && message.entries[0].data == context)
                .then_some(message.index)
        })
        .collect::<Vec<_>>();
    assert!(
        recounted.is_empty(),
        "old context got a reply at {recounted:?} after K={}",
        changed.applied_index
    );
    assert_pending(old.as_mut()).await;

    filters.recover();
    cluster.tick_node(1);
    assert_eq!(voters(&reader), vec![1, 2, 3]);
    assert!(matches!(old.await, Err(RaftReadIndexError::Unavailable)));
    let (fresh, requests) = reader.begin_read_index().unwrap();
    assert_ne!(requests[0].decode().unwrap().entries[0].data, context);
    cluster.drain_until_idle(requests);
    timeout(Duration::from_secs(2), fresh.complete())
        .await
        .unwrap()
        .unwrap()
        .with_snapshot(|_, index| assert!(index.get() >= changed.applied_index))
        .unwrap();
}

#[tokio::test(start_paused = true)]
async fn plan027_repeated_forwarded_read_cannot_release_a_newer_read() {
    for (removes_voter, wait) in [(true, 0), (false, 0), (true, 1001), (false, 1001)] {
        let mut cluster = if removes_voter {
            RuntimeRaftCluster::with_voters([1, 2, 3, 4])
        } else {
            RuntimeRaftCluster::three_node()
        };
        cluster.campaign(1);
        cluster.tick_node(1);
        let leader = cluster.node(1);
        let reader = cluster.node(2);
        let (old, requests) = reader.begin_read_index().unwrap();
        let [request] = requests.as_slice() else {
            panic!("expected one forwarded request");
        };
        let heartbeats = leader.step(request.clone()).unwrap();
        let answer = |voter| {
            let heartbeat = heartbeats
                .iter()
                .find(|wire| wire.decode().unwrap().to == voter)
                .unwrap();
            let [ack] = cluster
                .node(voter)
                .step(heartbeat.clone())
                .unwrap()
                .try_into()
                .unwrap();
            ack
        };
        let late = answer(3);
        if removes_voter {
            cluster.propose_remove_voter(1, 4).unwrap();
        } else {
            let ack = answer(2);
            cluster.drain_until_idle(leader.step(ack).unwrap());
            timeout(Duration::from_secs(2), old.complete())
                .await
                .unwrap()
                .unwrap();
        }

        tokio::time::advance(Duration::from_millis(wait)).await;
        let (new, messages) = leader.begin_read_index().unwrap();
        let mut new = pin!(new.complete());
        leader.step(request.clone()).unwrap();
        leader.step(late).unwrap();
        assert_pending(new.as_mut()).await;

        cluster.drain_until_idle(messages);
        timeout(Duration::from_secs(2), new).await.unwrap().unwrap();
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_partial_forwarded_ack_keeps_the_read_order() {
    let mut cluster = RuntimeRaftCluster::with_voters([1, 2, 3, 4, 5]);
    cluster.campaign(1);
    cluster.tick_node(1);
    let leader = cluster.node(1);
    let (older, heartbeats) = leader.begin_read_index().unwrap();
    let reader = cluster.node(2);
    let (newer, requests) = reader.begin_read_index().unwrap();
    let [request] = requests.as_slice() else {
        panic!("expected one forwarded request");
    };
    let newer_heartbeats = leader.step(request.clone()).unwrap();
    let answer = |heartbeats: &[RaftWireMessage], voter| {
        let heartbeat = heartbeats
            .iter()
            .find(|wire| wire.decode().unwrap().to == voter)
            .unwrap();
        let [ack] = cluster
            .node(voter)
            .step(heartbeat.clone())
            .unwrap()
            .try_into()
            .unwrap();
        ack
    };

    // One answer is not a quorum of five, so the newer read stays queued.
    assert!(leader
        .step(answer(&newer_heartbeats, 2))
        .unwrap()
        .is_empty());
    let mut replies = leader.step(answer(&heartbeats, 3)).unwrap();
    replies.extend(leader.step(answer(&heartbeats, 4)).unwrap());
    assert!(
        replies.is_empty(),
        "a quorum for the older read answered the newer one"
    );
    timeout(Duration::from_secs(2), older.complete())
        .await
        .unwrap()
        .unwrap();
    let mut newer = pin!(newer.complete());
    assert_pending(newer.as_mut()).await;

    cluster.drain_until_idle(newer_heartbeats);
    timeout(Duration::from_secs(2), newer)
        .await
        .unwrap()
        .unwrap();
}

#[tokio::test]
async fn plan027_new_configuration_proof_covers_configuration_index() {
    let mut cluster = RuntimeRaftCluster::with_voters([1, 2, 3, 4, 5]);
    cluster.campaign(1);
    cluster.propose_remove_voter(1, 5).unwrap();
    cluster.tick_node(1);
    let leader = cluster.node(1);
    let reader = cluster.node(2);
    let issued = reader.partition_snapshot().unwrap();
    assert_eq!(
        issued.applied_index,
        leader.partition_snapshot().unwrap().applied_index
    );
    assert_eq!(reader.voter_ids().unwrap().len(), 4);
    let (read, requests) = reader.begin_read_index().unwrap();
    let context = requests[0].decode().unwrap().entries[0].data.clone();
    let mut read = pin!(read.complete());

    let filters = cluster.filters();
    for kind in [MessageType::MsgAppend, MessageType::MsgHeartbeat] {
        filters.add_filter(
            RaftPacketFilter::new()
                .from(1)
                .to(2)
                .message_type(kind)
                .action(RaftFilterAction::Drop),
        );
    }
    cluster.propose_remove_voter(1, 4).unwrap();
    let newer = leader.partition_snapshot().unwrap();
    assert_eq!(newer.applied_index, issued.applied_index + 1);
    assert_eq!((newer.term, newer.epoch), (issued.term, issued.epoch));
    assert_eq!(leader.voter_ids().unwrap().len(), 3);
    let start = cluster.delivered().len();
    cluster.drain_until_idle(requests);
    let response = cluster.delivered()[start..]
        .iter()
        .map(|wire| wire.decode().unwrap())
        .find(|message| {
            message.get_msg_type() == MessageType::MsgReadIndexResp
                && message.to == 2
                && message.entries[0].data == context
        })
        .expect("leader must answer in its already-applied configuration");
    assert_eq!(response.index, newer.applied_index);
    assert_eq!(
        reader.partition_snapshot().unwrap().applied_index,
        issued.applied_index
    );
    assert_pending(read.as_mut()).await;
    filters.recover();
    cluster.tick_node(1);
    assert_eq!(
        reader.partition_snapshot().unwrap().applied_index,
        newer.applied_index
    );
    assert!(matches!(read.await, Err(RaftReadIndexError::Unavailable)));
}

#[tokio::test]
async fn committed_value_prefix_requires_exact_predecessor_and_recovers_from_snapshot() {
    use hydracache::{ClusterEpoch, PartitionId, PartitionValuePrefix};
    use hydracache_cluster_raft::RaftMetadataRuntime;

    let raft = RaftMetadataRuntime::single_node("w10c", 1).unwrap();
    raft.join_member(ClusterCandidate::member("owner"))
        .await
        .unwrap();
    let epoch = raft.partition_snapshot().unwrap().epoch;
    let partition = PartitionId::new(6);
    let first = PartitionValuePrefix {
        partition,
        epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    };
    raft.propose_value_prefix(first).unwrap();
    for invalid in [
        PartitionValuePrefix {
            version: 3,
            previous: [1; 32],
            digest: [3; 32],
            ..first
        },
        PartitionValuePrefix {
            version: 2,
            previous: [2; 32],
            digest: [4; 32],
            ..first
        },
        PartitionValuePrefix {
            epoch: ClusterEpoch::new(0),
            version: 2,
            previous: [1; 32],
            digest: [5; 32],
            ..first
        },
    ] {
        raft.propose_value_prefix(invalid).unwrap();
        assert_eq!(
            raft.partition_snapshot().unwrap().value_prefixes[&partition],
            first
        );
    }
    let second = PartitionValuePrefix {
        version: 2,
        previous: [1; 32],
        digest: [2; 32],
        ..first
    };
    raft.propose_value_prefix(second).unwrap();
    let recovered = RaftMetadataRuntime::from_snapshot(raft.export_snapshot()).unwrap();
    assert_eq!(
        recovered.partition_snapshot().unwrap().value_prefixes[&partition],
        second
    );
}

#[tokio::test]
async fn promotion_requires_exact_committed_cut_and_fences_delayed_certificate_after_recovery() {
    use hydracache::{
        ClusterEpoch, ClusterGeneration, ClusterReplicationStrategy, PartitionId,
        PartitionPromotion, PartitionReplicaIdentity, PartitionReplicaRepair, PartitionValuePrefix,
        RendezvousClusterOwnership,
    };
    use hydracache_cluster_raft::RaftMetadataRuntime;

    let raft = RaftMetadataRuntime::single_node("w10e", 1).unwrap();
    for node in ["old", "potential-backup", "spare"] {
        raft.join_member(ClusterCandidate::member(node))
            .await
            .unwrap();
    }
    let before = raft.partition_snapshot().unwrap();
    let partition = PartitionId::new(6);
    let ranked = RendezvousClusterOwnership
        .replicas_for_key("partition-6", &before.members, 2)
        .unwrap();
    let identity = |node| {
        let member = before
            .members
            .iter()
            .find(|member| member.node_id == node)
            .unwrap();
        PartitionReplicaIdentity {
            node,
            generation: member.generation,
        }
    };
    let old_owner = identity(ranked.primary);
    let new_owner = identity(ranked.backups[0].clone());
    let first = PartitionValuePrefix {
        partition,
        epoch: before.epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    };
    raft.propose_value_prefix(first).unwrap();
    let plan = PartitionPromotion {
        partition,
        old_epoch: before.epoch,
        new_epoch: ClusterEpoch::new(before.epoch.value() + 1),
        old_owner: old_owner.clone(),
        new_owner: new_owner.clone(),
        backups: vec![old_owner],
        required: Some(first),
        wave: None,
    };
    let wrong_backup = PartitionReplicaIdentity {
        node: plan.old_owner.node.clone(),
        generation: ClusterGeneration::new(plan.old_owner.generation.value() + 1),
    };
    for invalid in [
        PartitionPromotion {
            required: None,
            ..plan.clone()
        },
        PartitionPromotion {
            required: Some(PartitionValuePrefix {
                digest: [9; 32],
                ..first
            }),
            ..plan.clone()
        },
        PartitionPromotion {
            new_epoch: before.epoch,
            ..plan.clone()
        },
        PartitionPromotion {
            backups: vec![wrong_backup],
            ..plan.clone()
        },
        PartitionPromotion {
            backups: vec![new_owner],
            ..plan.clone()
        },
    ] {
        raft.propose_value_promotion(invalid).unwrap();
        let snapshot = raft.partition_snapshot().unwrap();
        assert_eq!(snapshot.epoch, before.epoch);
        assert!(snapshot.value_promotions.is_empty());
    }
    let (pending, _) = raft.begin_read_index().unwrap();
    let old_proof = pending.complete().await.unwrap();
    raft.propose_value_promotion(plan.clone()).unwrap();
    assert!(matches!(
        old_proof.with_snapshot(|_, _| panic!("old proof crossed the cut")),
        Err(RaftReadIndexError::Unavailable)
    ));
    let recovered = RaftMetadataRuntime::from_snapshot(raft.export_snapshot()).unwrap();
    for runtime in [&raft, &recovered] {
        let view = runtime.partition_snapshot().unwrap();
        assert_eq!(view.epoch, plan.new_epoch);
        assert_eq!(view.value_promotions[&partition], plan);
        assert_eq!(view.value_prefixes[&partition], first);
    }
    let delayed = PartitionValuePrefix {
        version: 2,
        previous: first.digest,
        digest: [2; 32],
        ..first
    };
    raft.propose_value_prefix(delayed).unwrap();
    assert_eq!(
        raft.partition_snapshot().unwrap().value_prefixes[&partition],
        first
    );
    let next = PartitionValuePrefix {
        epoch: plan.new_epoch,
        digest: [3; 32],
        ..delayed
    };
    raft.propose_value_prefix(next).unwrap();
    assert_eq!(
        raft.partition_snapshot().unwrap().value_prefixes[&partition],
        next
    );

    let target = identity(
        before
            .members
            .iter()
            .find(|member| {
                member.node_id != plan.old_owner.node && member.node_id != plan.new_owner.node
            })
            .unwrap()
            .node_id
            .clone(),
    );
    let repair = PartitionReplicaRepair {
        partition,
        old_epoch: plan.new_epoch,
        new_epoch: ClusterEpoch::new(plan.new_epoch.value() + 1),
        owner: plan.new_owner.clone(),
        replaced: plan.old_owner.clone(),
        target: target.clone(),
        required: Some(next),
        snapshot_digest: [8; 32],
        prior_backups: None,
        wave: None,
    };
    for invalid in [
        PartitionReplicaRepair {
            required: Some(first),
            ..repair.clone()
        },
        PartitionReplicaRepair {
            old_epoch: before.epoch,
            ..repair.clone()
        },
        PartitionReplicaRepair {
            replaced: target.clone(),
            ..repair.clone()
        },
        PartitionReplicaRepair {
            target: PartitionReplicaIdentity {
                generation: ClusterGeneration::new(target.generation.value() + 1),
                ..target.clone()
            },
            ..repair.clone()
        },
    ] {
        raft.propose_value_repair(invalid).unwrap();
        let snapshot = raft.partition_snapshot().unwrap();
        assert_eq!(snapshot.epoch, plan.new_epoch);
        assert_eq!(snapshot.value_promotions[&partition], plan);
        assert!(snapshot.value_repairs.is_empty());
    }
    let (pending, _) = raft.begin_read_index().unwrap();
    let proof = pending.complete().await.unwrap();
    raft.propose_value_repair(repair.clone()).unwrap();
    assert!(matches!(
        proof.with_snapshot(|_, _| panic!("old proof crossed the replica replacement")),
        Err(RaftReadIndexError::Unavailable)
    ));
    raft.propose_value_prefix(PartitionValuePrefix {
        version: 3,
        previous: next.digest,
        digest: [7; 32],
        ..next
    })
    .unwrap();
    let restored = RaftMetadataRuntime::from_snapshot(raft.export_snapshot()).unwrap();
    for runtime in [&raft, &restored] {
        let snapshot = runtime.partition_snapshot().unwrap();
        assert_eq!(snapshot.epoch, repair.new_epoch);
        assert_eq!(snapshot.value_repairs[&partition], repair);
        assert_eq!(snapshot.value_prefixes[&partition], next);
        assert_eq!(
            snapshot.value_promotions[&partition].backups,
            vec![target.clone()]
        );
        assert_eq!(
            snapshot.value_promotions[&partition].new_owner,
            plan.new_owner
        );
    }
    assert_eq!(
        raft.with_applied_partition_snapshot(|snapshot| snapshot.value_repairs[&partition].clone()),
        Some(repair)
    );
}

#[tokio::test]
async fn a_natural_repair_pins_the_committed_backup_and_controls_a_later_promotion() {
    use hydracache::{
        ClusterEpoch, ClusterReplicationStrategy, PartitionId, PartitionPromotion,
        PartitionReplicaIdentity, PartitionReplicaRepair, PartitionValuePrefix,
        RendezvousClusterOwnership,
    };
    use hydracache_cluster_raft::RaftMetadataRuntime;
    let raft = RaftMetadataRuntime::single_node("natural-repair", 1).unwrap();
    for node in ["a", "b", "c", "d"] {
        raft.join_member(ClusterCandidate::member(node))
            .await
            .unwrap();
    }
    let view = raft.partition_snapshot().unwrap();
    let partition = PartitionId::new(1);
    let ranked = RendezvousClusterOwnership
        .replicas_for_key("partition-1", &view.members, 2)
        .unwrap();
    let identity = |node| {
        let entry = view
            .members
            .iter()
            .find(|member| member.node_id == node)
            .unwrap();
        PartitionReplicaIdentity {
            node,
            generation: entry.generation,
        }
    };
    let owner = identity(ranked.primary);
    let backup = identity(ranked.backups[0].clone());
    let target = identity(
        view.members
            .iter()
            .find(|member| member.node_id != owner.node && member.node_id != backup.node)
            .unwrap()
            .node_id
            .clone(),
    );
    let prefix = PartitionValuePrefix {
        partition,
        epoch: view.epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    };
    raft.propose_value_prefix(prefix).unwrap();
    let repair = PartitionReplicaRepair {
        partition,
        old_epoch: view.epoch,
        new_epoch: ClusterEpoch::new(view.epoch.value() + 1),
        owner: owner.clone(),
        replaced: backup.clone(),
        target: target.clone(),
        required: Some(prefix),
        snapshot_digest: [4; 32],
        prior_backups: Some(vec![backup.clone()]),
        wave: None,
    };
    for wrong in [
        PartitionReplicaRepair {
            prior_backups: None,
            ..repair.clone()
        },
        PartitionReplicaRepair {
            prior_backups: Some(vec![target.clone()]),
            replaced: target.clone(),
            target: backup.clone(),
            ..repair.clone()
        },
    ] {
        raft.propose_value_repair(wrong).unwrap();
        assert!(raft
            .partition_snapshot()
            .unwrap()
            .value_assignment(partition)
            .is_none());
    }
    raft.propose_value_repair(repair.clone()).unwrap();
    let restored = RaftMetadataRuntime::from_snapshot(raft.export_snapshot()).unwrap();
    for runtime in [&raft, &restored] {
        assert_eq!(
            runtime
                .partition_snapshot()
                .unwrap()
                .value_assignment(partition),
            Some((owner.clone(), vec![target.clone()]))
        );
    }
    let promote = PartitionPromotion {
        partition,
        old_epoch: repair.new_epoch,
        new_epoch: ClusterEpoch::new(repair.new_epoch.value() + 1),
        old_owner: owner.clone(),
        new_owner: target.clone(),
        backups: vec![owner.clone()],
        required: Some(prefix),
        wave: None,
    };
    raft.propose_value_promotion(PartitionPromotion {
        new_owner: backup,
        ..promote.clone()
    })
    .unwrap();
    assert_eq!(raft.partition_snapshot().unwrap().epoch, repair.new_epoch);
    raft.propose_value_promotion(promote.clone()).unwrap();
    let final_view = raft.partition_snapshot().unwrap();
    assert_eq!(final_view.epoch, promote.new_epoch);
    assert_eq!(
        final_view.value_assignment(partition),
        Some((target, vec![owner]))
    );
    assert!(final_view.value_repairs.is_empty());
}

#[tokio::test]
async fn primary_wave_fences_other_owners_and_recovers_head_progress_and_cancellation() {
    use hydracache::{
        ClusterEpoch, ClusterReplicationStrategy, PartitionId, PartitionPromotion,
        PartitionReplicaIdentity, PartitionReplicaRepair, PartitionValuePrefix,
        PrimaryRebalanceCommand, PrimaryTransferTask, RendezvousClusterOwnership,
    };
    use hydracache_cluster_raft::RaftMetadataRuntime;

    let raft = RaftMetadataRuntime::single_node("primary-wave", 1).unwrap();
    for node in ["a", "b", "c", "d"] {
        raft.join_member(ClusterCandidate::member(node))
            .await
            .unwrap();
    }
    let initial = raft.partition_snapshot().unwrap();
    let identify = |node| {
        let entry = initial
            .members
            .iter()
            .find(|entry| entry.node_id == node)
            .unwrap();
        PartitionReplicaIdentity {
            node,
            generation: entry.generation,
        }
    };
    let natural = |partition: PartitionId| {
        let ranked = RendezvousClusterOwnership
            .replicas_for_key(
                &format!("partition-{}", partition.value()),
                &initial.members,
                2,
            )
            .unwrap();
        (
            identify(ranked.primary),
            identify(ranked.backups[0].clone()),
        )
    };
    let first = PartitionId::new(1);
    let (source, backup) = natural(first);
    let target = identify(
        initial
            .members
            .iter()
            .find(|entry| entry.node_id != source.node && entry.node_id != backup.node)
            .unwrap()
            .node_id
            .clone(),
    );
    let second = (2..271)
        .map(PartitionId::new)
        .find(|partition| natural(*partition).0 != source)
        .unwrap();
    let (next_source, next_target) = natural(second);
    let tasks = vec![
        PrimaryTransferTask {
            partition: first,
            source: source.clone(),
            target: target.clone(),
            recovery: false,
        },
        PrimaryTransferTask {
            partition: second,
            source: next_source,
            target: next_target,
            recovery: false,
        },
    ];
    let certificate = |partition, epoch, version, previous| PartitionValuePrefix {
        partition,
        epoch,
        version,
        previous,
        digest: [version as u8; 32],
    };
    let first_prefix = certificate(first, initial.epoch, 1, [0; 32]);
    let second_prefix = certificate(second, initial.epoch, 1, [0; 32]);
    raft.propose_value_prefix(first_prefix).unwrap();
    raft.propose_value_prefix(second_prefix).unwrap();
    let bump = |epoch: ClusterEpoch| ClusterEpoch::new(epoch.value() + 1);
    let id = bump(initial.epoch);
    let start = |id, tasks| PrimaryRebalanceCommand::Start {
        id,
        scope: [3; 32],
        sync_backups: 1,
        tasks,
    };
    raft.propose_primary_rebalance(start(id, vec![tasks[0].clone(), tasks[0].clone()]))
        .unwrap();
    assert!(raft
        .partition_snapshot()
        .unwrap()
        .primary_rebalance
        .is_none());
    raft.propose_primary_rebalance(start(id, tasks.clone()))
        .unwrap();
    let view = raft.partition_snapshot().unwrap();
    assert_eq!(view.epoch, id);
    assert_eq!(view.primary_rebalance.unwrap().head(), Some(&tasks[0]));
    raft.propose_primary_rebalance(start(bump(id), vec![tasks[1].clone()]))
        .unwrap();
    assert_eq!(raft.partition_snapshot().unwrap().epoch, id);
    let plan = |task: &PrimaryTransferTask, epoch, prefix, wave| PartitionPromotion {
        partition: task.partition,
        old_epoch: epoch,
        new_epoch: bump(epoch),
        old_owner: task.source.clone(),
        new_owner: task.target.clone(),
        backups: vec![task.source.clone()],
        required: Some(prefix),
        wave,
    };
    for blocked in [
        plan(&tasks[1], id, second_prefix, Some(id)),
        plan(&tasks[1], id, second_prefix, None),
        plan(&tasks[0], id, first_prefix, Some(id)),
    ] {
        raft.propose_value_promotion(blocked).unwrap();
        assert_eq!(raft.partition_snapshot().unwrap().epoch, id);
    }
    let seed_epoch = bump(id);
    let seed = PartitionReplicaRepair {
        partition: first,
        old_epoch: id,
        new_epoch: seed_epoch,
        owner: source.clone(),
        replaced: backup.clone(),
        target: target.clone(),
        required: Some(first_prefix),
        snapshot_digest: [8; 32],
        prior_backups: Some(vec![backup.clone()]),
        wave: Some(id),
    };
    raft.propose_value_repair(PartitionReplicaRepair {
        wave: None,
        ..seed.clone()
    })
    .unwrap();
    assert_eq!(raft.partition_snapshot().unwrap().epoch, id);
    raft.propose_value_repair(seed).unwrap();
    let newer = certificate(first, seed_epoch, 2, first_prefix.digest);
    raft.propose_value_prefix(newer).unwrap();
    for invalid in [
        plan(&tasks[0], seed_epoch, first_prefix, Some(id)),
        PartitionPromotion {
            backups: vec![backup],
            ..plan(&tasks[0], seed_epoch, newer, Some(id))
        },
    ] {
        raft.propose_value_promotion(invalid).unwrap();
        assert_eq!(raft.partition_snapshot().unwrap().epoch, seed_epoch);
    }
    let first_cut = plan(&tasks[0], seed_epoch, newer, Some(id));
    raft.propose_value_promotion(first_cut.clone()).unwrap();
    let restored = RaftMetadataRuntime::from_snapshot(raft.export_snapshot()).unwrap();
    for runtime in [&raft, &restored] {
        let view = runtime.partition_snapshot().unwrap();
        assert_eq!(
            view.value_assignment(first),
            Some((target.clone(), vec![source.clone()]))
        );
        let wave = view.primary_rebalance.unwrap();
        assert_eq!(wave.completed, 1);
        assert_eq!(wave.head(), Some(&tasks[1]));
    }
    let second_cut = plan(&tasks[1], first_cut.new_epoch, second_prefix, Some(id));
    raft.propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
        id,
        at_epoch: first_cut.new_epoch,
    })
    .unwrap();
    raft.propose_value_promotion(second_cut).unwrap();
    let stopped = raft.partition_snapshot().unwrap();
    assert_eq!(stopped.epoch, bump(first_cut.new_epoch));
    let closed = stopped.primary_rebalance.as_ref().unwrap();
    assert!(closed.cancelled);
    assert_eq!(closed.completed, 1);
    assert!(stopped.value_assignment(second).is_none());

    let next_wave = bump(stopped.epoch);
    raft.propose_primary_rebalance(start(next_wave, vec![tasks[1].clone()]))
        .unwrap();
    raft.propose_value_promotion(plan(&tasks[1], next_wave, second_prefix, Some(id)))
        .unwrap();
    assert_eq!(raft.partition_snapshot().unwrap().epoch, next_wave);
    raft.propose_value_promotion(plan(&tasks[1], next_wave, second_prefix, Some(next_wave)))
        .unwrap();
    let complete = raft
        .partition_snapshot()
        .unwrap()
        .primary_rebalance
        .unwrap();
    assert_eq!(complete.completed, 1);
    assert!(!complete.cancelled && complete.head().is_none());
}

#[tokio::test]
async fn rf2_recovery_wave_requires_the_assigned_backup_and_exact_prefix() {
    use hydracache::{
        ClusterEpoch, ClusterReplicationStrategy, PartitionId, PartitionPromotion,
        PartitionReplicaIdentity, PartitionReplicaRepair, PartitionValuePrefix,
        PrimaryRebalanceCommand, PrimaryTransferTask, RendezvousClusterOwnership,
    };
    use hydracache_cluster_raft::RaftMetadataRuntime;

    let raft = RaftMetadataRuntime::single_node("recovery-wave", 1).unwrap();
    for node in ["a", "b", "c"] {
        raft.join_member(ClusterCandidate::member(node))
            .await
            .unwrap();
    }
    let snapshot = raft.partition_snapshot().unwrap();
    let partition = PartitionId::new(12);
    let assignment = RendezvousClusterOwnership
        .replicas_for_key("partition-12", &snapshot.members, 2)
        .unwrap();
    let identity = |node| {
        let member = snapshot
            .members
            .iter()
            .find(|member| member.node_id == node)
            .unwrap();
        PartitionReplicaIdentity {
            node,
            generation: member.generation,
        }
    };
    let source = identity(assignment.primary);
    let target = identity(assignment.backups[0].clone());
    let spare = identity(
        snapshot
            .members
            .iter()
            .find(|member| member.node_id != source.node && member.node_id != target.node)
            .unwrap()
            .node_id
            .clone(),
    );
    let bump = |epoch: ClusterEpoch| ClusterEpoch::new(epoch.value() + 1);
    let id = bump(snapshot.epoch);
    let prefix = PartitionValuePrefix {
        partition,
        epoch: snapshot.epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    };
    raft.propose_value_prefix(prefix).unwrap();
    let start = |target, sync_backups| PrimaryRebalanceCommand::Start {
        id,
        scope: [4; 32],
        sync_backups,
        tasks: vec![PrimaryTransferTask {
            partition,
            source: source.clone(),
            target,
            recovery: true,
        }],
    };
    raft.propose_primary_rebalance(start(spare.clone(), 1))
        .unwrap();
    raft.propose_primary_rebalance(start(target.clone(), 2))
        .unwrap();
    assert!(raft
        .partition_snapshot()
        .unwrap()
        .primary_rebalance
        .is_none());
    raft.propose_primary_rebalance(start(target.clone(), 1))
        .unwrap();
    let active = raft.partition_snapshot().unwrap();
    assert_eq!(active.epoch, id);
    assert!(active.primary_rebalance.unwrap().head().unwrap().recovery);
    raft.propose_value_repair(PartitionReplicaRepair {
        partition,
        old_epoch: id,
        new_epoch: bump(id),
        owner: source.clone(),
        replaced: target.clone(),
        target: spare,
        required: Some(prefix),
        snapshot_digest: [8; 32],
        prior_backups: Some(vec![target.clone()]),
        wave: Some(id),
    })
    .unwrap();
    let promote = |required, wave| PartitionPromotion {
        partition,
        old_epoch: id,
        new_epoch: bump(id),
        old_owner: source.clone(),
        new_owner: target.clone(),
        required: Some(required),
        backups: vec![source.clone()],
        wave,
    };
    raft.propose_value_promotion(promote(prefix, None)).unwrap();
    raft.propose_value_promotion(promote(
        PartitionValuePrefix {
            digest: [2; 32],
            ..prefix
        },
        Some(id),
    ))
    .unwrap();
    assert_eq!(raft.partition_snapshot().unwrap().epoch, id);
    raft.propose_value_promotion(promote(prefix, Some(id)))
        .unwrap();
    let durable = RaftMetadataRuntime::from_snapshot(raft.export_snapshot()).unwrap();
    let applied = durable.partition_snapshot().unwrap();
    assert_eq!(
        applied.value_assignment(partition),
        Some((target, vec![source]))
    );
    assert_eq!(applied.value_prefixes[&partition], prefix);
    let wave = applied.primary_rebalance.unwrap();
    assert_eq!(wave.completed, 1);
    assert!(wave.tasks[0].recovery && wave.head().is_none());
}
