use std::cell::RefCell;
use std::future::{ready, Future};
use std::pin::{pin, Pin};

use hydracache::{CacheResult, ClusterControlPlane, ClusterGeneration, ClusterNodeId};
use hydracache_cluster_raft::RaftWireMessage;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use raft::eraftpb::MessageType;
use tokio::sync::mpsc::{self, error::TryRecvError, UnboundedReceiver, UnboundedSender};

use super::*;

const LEADER: u64 = 1;
const OWNER: u64 = 2;
const OTHER: u64 = 3;
const DEPARTING: &str = "departing";
const SECOND_DEPARTING: &str = "second-departing";
const BUDGET: Duration = Duration::from_millis(100);

struct RequestSink(UnboundedSender<RaftWireMessage>);

#[async_trait::async_trait]
impl RaftMessageSink for RequestSink {
    async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
        self.0.send(message).expect("Raft probe receiver alive");
        Ok(())
    }
}

pub(crate) fn record_requests() -> (Arc<dyn RaftMessageSink>, UnboundedReceiver<RaftWireMessage>) {
    let (sender, receiver) = mpsc::unbounded_channel();
    (Arc::new(RequestSink(sender)), receiver)
}

async fn request_initial_put_read_index<'a, S: RaftLogStore>(
    owner: &'a RaftMetadataRuntime<S>,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
    mut allow_refresh: impl FnMut() -> bool,
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    super::request_initial_put_read_index(
        owner,
        transport,
        deadline,
        super::InitialPutRead::First(owner.partition_snapshot().unwrap().epoch, None),
        None,
        |_, _, _| allow_refresh(),
        |_| true,
        #[cfg(feature = "od7-read-trace")]
        (|_| {}, &mut Vec::new()),
    )
    .await
}

async fn network() -> RuntimeRaftCluster {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(LEADER);
    for member in [DEPARTING, SECOND_DEPARTING] {
        cluster.join_member(LEADER, member).await.unwrap();
    }
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .from(LEADER)
            .to(OWNER)
            .message_type(MessageType::MsgReadIndexResp)
            .action(RaftFilterAction::Hold),
    );
    cluster
}

async fn next_request(
    wait: Pin<&mut impl Future>,
    received: &mut UnboundedReceiver<RaftWireMessage>,
) -> RaftWireMessage {
    let message = tokio::select! {
        biased;
        _ = wait => panic!("ReadIndex finished before issuing the expected request"),
        message = received.recv() => message.expect("Raft probe sender alive"),
    };
    assert_eq!(message.from, OWNER);
    assert_eq!(message.to, LEADER);
    assert_eq!(
        message.decode().unwrap().get_msg_type(),
        MessageType::MsgReadIndex
    );
    message
}

fn assert_no_request(received: &mut UnboundedReceiver<RaftWireMessage>) {
    assert!(matches!(received.try_recv(), Err(TryRecvError::Empty)));
}

fn hold_response(cluster: &mut RuntimeRaftCluster, request: RaftWireMessage) -> RaftWireMessage {
    let context = request.decode().unwrap().entries[0].data.clone();
    cluster.drain_until_idle([request]);
    let [response]: [RaftWireMessage; 1] = cluster.filters().release_held().try_into().unwrap();
    let decoded = response.decode().unwrap();
    assert_eq!(decoded.get_msg_type(), MessageType::MsgReadIndexResp);
    assert_eq!(decoded.entries[0].data, context);
    response
}

async fn assert_pending(wait: Pin<&mut impl Future>) {
    tokio::select! {
        biased;
        _ = wait => panic!("operation completed before its expected Raft message"),
        _ = ready(()) => {}
    }
}

async fn advance_epoch(cluster: &mut RuntimeRaftCluster, member: &str) {
    let leader = cluster.node(LEADER);
    let member = ClusterNodeId::from(member);
    let mut departure = pin!(leader.leave(&member, ClusterGeneration::new(1)));
    assert_pending(departure.as_mut()).await;
    cluster.drain_until_idle(leader.take_outbound_messages());
    departure.await.unwrap().unwrap();
}

#[tokio::test(start_paused = true)]
async fn fresh_context_is_independent_of_the_delayed_reply_after_epoch_only_cancellation() {
    for refresh in [false, true] {
        let mut cluster = network().await;
        let owner = cluster.node(OWNER);
        let before = owner.partition_snapshot().unwrap();
        let voters = owner.voter_ids().unwrap();
        let (transport, mut requests) = record_requests();
        let deadline = Instant::now() + BUDGET;
        let mut read = pin!(async {
            if refresh {
                request_initial_put_read_index(&owner, &transport, deadline, || true).await
            } else {
                request_read_index(&owner, &transport, deadline).await
            }
        });
        let first = next_request(read.as_mut(), &mut requests).await;
        let late = hold_response(&mut cluster, first);
        assert_pending(read.as_mut()).await;

        advance_epoch(&mut cluster, DEPARTING).await;
        let after = owner.partition_snapshot().unwrap();
        assert_eq!(after.epoch.value(), before.epoch.value() + 1);
        assert_eq!(after.term, before.term);
        assert_eq!(owner.leader_id(), Some(LEADER));
        assert_eq!(owner.voter_ids().unwrap(), voters);

        if !refresh {
            assert_eq!(read.await.err(), Some(unavailable()));
            assert_no_request(&mut requests);
            continue;
        }
        let second = next_request(read.as_mut(), &mut requests).await;
        let fresh = hold_response(&mut cluster, second);
        assert_ne!(
            late.decode().unwrap().entries,
            fresh.decode().unwrap().entries
        );
        assert!(owner.step(late).unwrap().is_empty());
        assert_pending(read.as_mut()).await;
        assert!(owner.step(fresh).unwrap().is_empty());
        read.await
            .unwrap()
            .with_snapshot(|snapshot, index| {
                assert_eq!(snapshot.epoch, after.epoch);
                assert!(index.get() >= after.applied_index);
            })
            .unwrap();
        assert_no_request(&mut requests);
    }
}

#[tokio::test(start_paused = true)]
async fn a_second_epoch_cancellation_cannot_issue_a_third_read_index() {
    let mut cluster = network().await;
    let owner = cluster.node(OWNER);
    let (transport, mut requests) = record_requests();
    let mut read = pin!(request_initial_put_read_index(
        &owner,
        &transport,
        Instant::now() + BUDGET,
        || true,
    ));
    let first = next_request(read.as_mut(), &mut requests).await;
    let _first_reply = hold_response(&mut cluster, first);
    advance_epoch(&mut cluster, DEPARTING).await;
    let second = next_request(read.as_mut(), &mut requests).await;
    let _second_reply = hold_response(&mut cluster, second);
    advance_epoch(&mut cluster, SECOND_DEPARTING).await;
    assert_eq!(read.await.err(), Some(unavailable()));
    assert_no_request(&mut requests);
}

#[tokio::test(start_paused = true)]
async fn leader_and_voter_changes_do_not_authorize_another_read_index() {
    for change_leader in [true, false] {
        let mut cluster = network().await;
        let owner = cluster.node(OWNER);
        let before = owner.partition_snapshot().unwrap();
        let old_voters = owner.voter_ids().unwrap();
        let (transport, mut requests) = record_requests();
        let mut read = pin!(request_initial_put_read_index(
            &owner,
            &transport,
            Instant::now() + BUDGET,
            || panic!("non-epoch authority change granted a refresh"),
        ));
        let first = next_request(read.as_mut(), &mut requests).await;
        let _reply = hold_response(&mut cluster, first);
        if change_leader {
            cluster.request_leadership_transfer(LEADER, OTHER).unwrap();
            assert_eq!(owner.leader_id(), Some(OTHER));
            assert!(owner.partition_snapshot().unwrap().term > before.term);
        } else {
            cluster.propose_remove_voter(LEADER, OTHER).unwrap();
            assert_eq!(owner.partition_snapshot().unwrap().term, before.term);
            assert_ne!(owner.voter_ids().unwrap(), old_voters);
        }
        assert_eq!(owner.partition_snapshot().unwrap().epoch, before.epoch);
        assert_eq!(read.await.err(), Some(unavailable()));
        assert_no_request(&mut requests);
    }
}

#[tokio::test(start_paused = true)]
async fn refresh_revalidates_its_authority_at_issue() {
    let cluster = RefCell::new(network().await);
    let owner = cluster.borrow().node(OWNER);
    let leader = cluster.borrow().node(LEADER);
    let (transport, mut requests) = record_requests();
    let mut read = pin!(request_initial_put_read_index(
        &owner,
        &transport,
        Instant::now() + BUDGET,
        || {
            cluster
                .borrow_mut()
                .request_leadership_transfer(LEADER, OTHER)
                .unwrap();
            assert_eq!(owner.leader_id(), Some(OTHER));
            true
        },
    ));
    let first = next_request(read.as_mut(), &mut requests).await;
    let _reply = hold_response(&mut cluster.borrow_mut(), first);
    let departing = ClusterNodeId::from(DEPARTING);
    let mut departure = pin!(leader.leave(&departing, ClusterGeneration::new(1)));
    assert_pending(departure.as_mut()).await;
    cluster
        .borrow_mut()
        .drain_until_idle(leader.take_outbound_messages());
    departure.await.unwrap().unwrap();

    assert_eq!(read.await.err(), Some(unavailable()));
    assert_eq!(owner.leader_id(), Some(OTHER));
    assert_no_request(&mut requests);
}

#[tokio::test(start_paused = true)]
async fn route_gate_can_refuse_a_confirmed_epoch_only_refresh() {
    let mut cluster = network().await;
    let owner = cluster.node(OWNER);
    let (transport, mut requests) = record_requests();
    let called = std::cell::Cell::new(false);
    let mut read = pin!(request_initial_put_read_index(
        &owner,
        &transport,
        Instant::now() + BUDGET,
        || {
            called.set(true);
            false
        },
    ));
    let first = next_request(read.as_mut(), &mut requests).await;
    let _reply = hold_response(&mut cluster, first);
    advance_epoch(&mut cluster, DEPARTING).await;
    assert_eq!(read.await.err(), Some(unavailable()));
    assert!(called.get());
    assert_no_request(&mut requests);
}

#[tokio::test(start_paused = true)]
async fn quorum_loss_uses_the_original_deadline_after_refresh() {
    let mut cluster = network().await;
    let owner = cluster.node(OWNER);
    let (transport, mut requests) = record_requests();
    let deadline = Instant::now() + BUDGET;
    let mut read = pin!(request_initial_put_read_index(
        &owner,
        &transport,
        deadline,
        || true
    ));
    let first = next_request(read.as_mut(), &mut requests).await;
    let _reply = hold_response(&mut cluster, first);
    advance_epoch(&mut cluster, DEPARTING).await;
    // Let the first attempt use a distinct part of the virtual time budget.
    tokio::time::sleep_until(deadline - BUDGET / 2).await;
    assert!(Instant::now() < deadline);
    let second = next_request(read.as_mut(), &mut requests).await;
    cluster.filters().isolate(LEADER, [OWNER, OTHER]);
    cluster.drain_until_idle([second]);

    tokio::time::sleep_until(deadline - Duration::from_millis(5)).await;
    assert_pending(read.as_mut()).await;
    // The later timer bounds the wait while letting Tokio drive both timers.
    let error = tokio::select! {
        biased;
        result = read.as_mut() => result.err(),
        _ = tokio::time::sleep_until(deadline + Duration::from_millis(2)) => {
            panic!("refresh still pending after the original deadline")
        }
    };
    assert_eq!(error, Some(deadline_exceeded()));
    assert_no_request(&mut requests);
}

#[tokio::test(start_paused = true)]
async fn cancellation_observed_at_deadline_cannot_issue_another_read_index() {
    let mut cluster = network().await;
    let owner = cluster.node(OWNER);
    let (transport, mut requests) = record_requests();
    let deadline = Instant::now() + BUDGET;
    let mut read = pin!(request_initial_put_read_index(
        &owner,
        &transport,
        deadline,
        || panic!("expired invocation reached the refresh gate"),
    ));
    let first = next_request(read.as_mut(), &mut requests).await;
    let _reply = hold_response(&mut cluster, first);
    advance_epoch(&mut cluster, DEPARTING).await;
    // The Raft cancellation is already ready, but the caller has not polled it.
    tokio::time::advance(BUDGET).await;
    assert_eq!(read.await.err(), Some(deadline_exceeded()));
    assert_no_request(&mut requests);
}

#[tokio::test(start_paused = true)]
async fn dropping_a_refresh_drops_its_pending_read_index() {
    let mut cluster = network().await;
    let owner = cluster.node(OWNER);
    let (transport, mut requests) = record_requests();
    let deadline = Instant::now() + BUDGET;
    let mut read = Box::pin(request_initial_put_read_index(
        &owner,
        &transport,
        deadline,
        || true,
    ));
    let first = next_request(read.as_mut(), &mut requests).await;
    let first_late = hold_response(&mut cluster, first);
    advance_epoch(&mut cluster, DEPARTING).await;
    let second = next_request(read.as_mut(), &mut requests).await;
    let second_late = hold_response(&mut cluster, second);
    drop(read);

    // A dropped request must return its slot to the actual Raft runtime.
    let reserved: Vec<_> = (0..256)
        .map(|_| owner.begin_read_index().unwrap().0)
        .collect();
    assert!(matches!(
        owner.begin_read_index(),
        Err(RaftReadIndexError::Busy)
    ));
    drop(reserved);

    let mut independent = pin!(request_read_index(&owner, &transport, deadline));
    let request = next_request(independent.as_mut(), &mut requests).await;
    let response = hold_response(&mut cluster, request);
    assert!(owner.step(first_late).unwrap().is_empty());
    assert!(owner.step(second_late).unwrap().is_empty());
    assert_pending(independent.as_mut()).await;
    assert!(owner.step(response).unwrap().is_empty());
    assert!(independent.await.is_ok());
    assert_no_request(&mut requests);
}
