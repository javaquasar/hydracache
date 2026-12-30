use std::future::ready;
use std::time::Duration;

use hydracache::{
    ClusterGeneration, ClusterReplicationStrategy, PartitionId, PartitionReplicaIdentity,
    PartitionValuePrefix, RendezvousClusterOwnership,
};
use hydracache_cluster_raft::{
    InMemoryRaftLogStore, RaftMetadataRuntime, RaftPutProposal, RaftPutWatch, RaftReadIndexError,
    RaftReadIndexProof, RaftRuntimeRole, RaftWireMessage,
};
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use raft::eraftpb::MessageType;
use tokio::time::{advance, timeout, Instant, Interval};

use super::{grid_drive_interval, GRID_DRIVE_INTERVAL};

const LEADER: u64 = 1;
const FOLLOWER: u64 = 2;
const VOTER: u64 = 3;

fn elected_cluster() -> RuntimeRaftCluster {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(LEADER);
    assert_eq!(cluster.node(FOLLOWER).leader_id(), Some(LEADER));
    cluster
}

fn take_message(messages: Vec<RaftWireMessage>, to: u64, kind: MessageType) -> RaftWireMessage {
    messages
        .into_iter()
        .find(|message| message.to == to && message.decode().unwrap().get_msg_type() == kind)
        .expect("Raft emitted the expected message")
}

fn heartbeat(cluster: &RuntimeRaftCluster) -> RaftWireMessage {
    take_message(
        cluster.node(LEADER).tick().unwrap(),
        FOLLOWER,
        MessageType::MsgHeartbeat,
    )
}

async fn next_tick(interval: &mut Interval) {
    timeout(2 * GRID_DRIVE_INTERVAL, interval.tick())
        .await
        .expect("the grid drive stopped ticking");
}

async fn reach_pre_vote(
    interval: &mut Interval,
    follower: &RaftMetadataRuntime,
) -> Vec<RaftWireMessage> {
    // The testkit uses five election ticks and raft-rs randomizes in [5, 10).
    for tick in 1..=9 {
        next_tick(interval).await;
        let messages = follower.tick().unwrap();
        if !messages.is_empty() {
            assert!((5..=9).contains(&tick));
            assert_eq!(follower.snapshot().role, RaftRuntimeRole::Candidate);
            assert_eq!(follower.leader_id(), None);
            assert!(messages.iter().all(|message| {
                message.decode().unwrap().get_msg_type() == MessageType::MsgRequestPreVote
            }));
            return messages;
        }
        assert_eq!(follower.leader_id(), Some(LEADER));
    }
    panic!("the follower did not start pre-vote within its election timeout");
}

async fn watched_proof<'a>(
    cluster: &mut RuntimeRaftCluster,
    follower: &'a RaftMetadataRuntime,
    watch: &RaftPutWatch<'a, InMemoryRaftLogStore>,
) -> RaftReadIndexProof<'a, InMemoryRaftLogStore> {
    let (pending, messages) = follower
        .begin_watched_initial_put_read_index(
            follower.partition_snapshot().unwrap().epoch,
            watch,
            #[cfg(feature = "od7-read-trace")]
            false,
        )
        .unwrap();
    cluster.drain_until_idle(messages);
    timeout(GRID_DRIVE_INTERVAL, pending.complete())
        .await
        .unwrap()
        .unwrap()
}

#[tokio::test(start_paused = true)]
async fn e1_pause_resumes_with_one_tick_after_fresh_heartbeat() {
    let cluster = elected_cluster();
    let follower = cluster.node(FOLLOWER);
    let mut interval = grid_drive_interval();
    let started = Instant::now();
    assert_eq!(interval.tick().await, started);
    follower.tick().unwrap();
    advance(Duration::from_millis(500)).await;
    follower.step(heartbeat(&cluster)).unwrap();

    next_tick(&mut interval).await;
    follower.tick().unwrap();
    let mut resumed_ticks = 1;
    while tokio::select! {
        biased;
        _ = interval.tick() => true,
        _ = ready(()) => false,
    } {
        follower.tick().unwrap();
        resumed_ticks += 1;
    }
    assert_eq!((resumed_ticks, follower.leader_id()), (1, Some(LEADER)));
}

#[tokio::test(start_paused = true)]
async fn e2_resume_at_499_ms_schedules_a_full_period() {
    let mut interval = grid_drive_interval();
    next_tick(&mut interval).await;
    advance(Duration::from_millis(499)).await;
    next_tick(&mut interval).await;
    let resumed = Instant::now();
    next_tick(&mut interval).await;
    assert_eq!(Instant::now() - resumed, GRID_DRIVE_INTERVAL);
}

#[tokio::test(start_paused = true)]
async fn e3_wait_after_waking_can_still_compress_raft_ticks() {
    let cluster = elected_cluster();
    let follower = cluster.node(FOLLOWER);
    let mut interval = grid_drive_interval();
    next_tick(&mut interval).await;
    follower.tick().unwrap();
    advance(Duration::from_millis(499)).await;

    let mutex_held = std::sync::Arc::new(tokio::sync::Notify::new());
    let (release, hold) = std::sync::mpsc::channel();
    let lock_holder = std::thread::spawn({
        let follower = follower.clone();
        let mutex_held = mutex_held.clone();
        move || {
            follower
                .with_applied_partition_snapshot(|_| {
                    mutex_held.notify_one();
                    hold.recv().unwrap();
                })
                .unwrap();
        }
    });
    mutex_held.notified().await;
    next_tick(&mut interval).await;
    let (attempting, wait_for_attempt) = std::sync::mpsc::channel();
    let waiting_tick = std::thread::spawn({
        let follower = follower.clone();
        move || {
            attempting.send(()).unwrap();
            follower.tick().unwrap();
        }
    });
    wait_for_attempt.recv().unwrap();
    advance(GRID_DRIVE_INTERVAL - Duration::from_millis(1)).await;
    release.send(()).unwrap();
    lock_holder.join().unwrap();
    waiting_tick.join().unwrap();
    let previous_tick = Instant::now();

    next_tick(&mut interval).await;
    follower.tick().unwrap();
    assert_eq!(Instant::now() - previous_tick, Duration::from_millis(1));
    assert_eq!(follower.leader_id(), Some(LEADER));
}

#[tokio::test(start_paused = true)]
async fn e4_lost_leader_is_replaced_after_a_drive_pause() {
    let mut cluster = elected_cluster();
    let follower = cluster.node(FOLLOWER);
    let old_term = follower.snapshot().term;
    let mut interval = grid_drive_interval();
    next_tick(&mut interval).await;
    advance(Duration::from_millis(500)).await;

    let pre_vote = reach_pre_vote(&mut interval, &follower).await;
    assert_eq!(follower.snapshot().term, old_term);
    // The original leader is unreachable. The other surviving voter is enough.
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .recv(LEADER)
            .action(RaftFilterAction::Drop),
    );
    cluster.drain_until_idle(pre_vote);
    let elected = follower.snapshot();
    assert_eq!(elected.role, RaftRuntimeRole::Leader);
    assert_eq!(elected.term, old_term + 1);
    assert_eq!(cluster.node(VOTER).leader_id(), Some(FOLLOWER));
}

#[tokio::test(start_paused = true)]
async fn e5_six_heartbeat_recoveries_revoke_old_proofs_in_the_same_term() {
    let mut cluster = elected_cluster();
    cluster.join_member(LEADER, "owner").await.unwrap();
    cluster.join_member(LEADER, "backup").await.unwrap();
    let follower = cluster.node(FOLLOWER);
    let members = follower.members();
    let owner = PartitionReplicaIdentity {
        node: RendezvousClusterOwnership
            .replicas_for_key("partition-0", &members, 2)
            .unwrap()
            .primary,
        generation: ClusterGeneration::new(1),
    };
    let prefix = PartitionValuePrefix {
        partition: PartitionId::new(0),
        epoch: follower.partition_snapshot().unwrap().epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    };
    let watch_owner = || {
        follower
            .watch_put(prefix.partition, &owner, 1)
            .unwrap()
            .1
            .expect("the partition owner can register its PUT")
    };
    let term = follower.snapshot().term;
    let mut interval = grid_drive_interval();
    for _ in 0..6 {
        follower.step(heartbeat(&cluster)).unwrap();
        let mut watch = watch_owner();
        let during_election = watched_proof(&mut cluster, &follower, &watch).await;
        let proof = watched_proof(&mut cluster, &follower, &watch).await;

        // The server drops a revoked registration and proposes an ordinary PUT
        // under the same proof, so only the direct proposal must be rejected.
        let _held_pre_votes = reach_pre_vote(&mut interval, &follower).await;
        assert_eq!(follower.snapshot().term, term);
        assert!(!watch.intact());
        assert!(matches!(
            during_election.with_initial_put_fence(|_, _| ()),
            Err((_, None))
        ));
        follower.step(heartbeat(&cluster)).unwrap();
        assert_eq!(follower.snapshot().role, RaftRuntimeRole::Follower);
        assert_eq!(follower.leader_id(), Some(LEADER));
        assert_eq!(follower.snapshot().term, term);
        match proof.with_initial_put_fence(|_, _| ()) {
            Ok(((), fence)) => assert!(matches!(
                fence.propose_direct_put(&mut watch, prefix, None, |_| true),
                RaftPutProposal::Fatal(RaftReadIndexError::Unavailable)
            )),
            Err((_, permit)) => assert!(permit.is_none()),
        }
        assert!(follower.take_outbound_messages().is_empty());
        assert!(follower
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .is_empty());
    }
    let mut fresh_watch = watch_owner();
    let (_, fence) = watched_proof(&mut cluster, &follower, &fresh_watch)
        .await
        .with_initial_put_fence(|_, _| ())
        .ok()
        .expect("fresh proof can prepare its PUT");
    assert!(matches!(
        fence.propose_direct_put(&mut fresh_watch, prefix, None, |_| true),
        RaftPutProposal::Submitted
    ));
    cluster.drain_until_idle(follower.take_outbound_messages());
    assert_eq!(
        follower.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
        prefix
    );
}

#[tokio::test(start_paused = true)]
async fn e6_pre_vote_reply_before_heartbeat_starts_a_new_term() {
    let cluster = elected_cluster();
    let follower = cluster.node(FOLLOWER);
    let voter = cluster.node(VOTER);
    let term = follower.snapshot().term;
    let old_heartbeat = heartbeat(&cluster);
    let mut interval = grid_drive_interval();
    let pre_votes = reach_pre_vote(&mut interval, &follower).await;
    let request = take_message(pre_votes, VOTER, MessageType::MsgRequestPreVote);

    // The voter still knows the old leader and grants pre-vote for an up-to-date log.
    assert_eq!(voter.leader_id(), Some(LEADER));
    let reply = take_message(
        voter.step(request).unwrap(),
        FOLLOWER,
        MessageType::MsgRequestPreVoteResponse,
    );
    assert!(!reply.decode().unwrap().reject);
    assert_eq!(voter.snapshot().term, term);
    let votes = follower.step(reply).unwrap();
    let _vote = take_message(votes, VOTER, MessageType::MsgRequestVote);
    assert_eq!(follower.snapshot().term, term + 1);
    follower.step(old_heartbeat).unwrap();
    assert_eq!(follower.snapshot().role, RaftRuntimeRole::Candidate);
    assert_eq!(follower.snapshot().term, term + 1);
    assert_eq!(follower.leader_id(), None);
}
