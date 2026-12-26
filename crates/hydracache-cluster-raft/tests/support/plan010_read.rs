use super::{assert_pending, pin, timeout, Duration, MessageType, RuntimeRaftCluster};
use hydracache::{ClusterControlPlane, ClusterGeneration, ClusterNodeId};
use hydracache_cluster_raft::{
    RaftMetadataRuntime, RaftReadIndexError, RaftRuntimeRole, ReadIndexAuthorityChanges,
    ReadIndexCallerOutcome, ReadIndexObservation, ReadIndexRetirement, ReadIndexRetirementReason,
};

fn authority_removal(observation: &ReadIndexObservation) -> ReadIndexRetirement {
    let diagnostic = observation.snapshot();
    let retirement = diagnostic.retired.expect("authority took the reservation");
    assert_eq!(
        retirement.reason,
        ReadIndexRetirementReason::AuthorityChanged
    );
    assert_eq!(diagnostic.caller, ReadIndexCallerOutcome::ChannelClosed);
    assert_eq!(retirement.read_state_index, None);
    retirement
}

#[tokio::test]
async fn leadership_transfer_records_the_first_loss_before_the_next_leader_is_known() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let leader = cluster.node(1);
    let (request, _) = leader.begin_read_index_observed().unwrap();
    let observation = request.trace_observation().unwrap();
    let before = observation.snapshot();
    assert_eq!(before.context, request.trace_context());
    assert_eq!(before.issued.leader, Some(1));
    assert_eq!(before.issued.role, RaftRuntimeRole::Leader);
    assert!(before.issued.eligible);
    assert_eq!(before.retired, None);
    let mut waiting = pin!(request.complete());
    assert_pending(waiting.as_mut()).await;

    cluster.request_leadership_transfer(1, 2).unwrap();
    assert_eq!(cluster.leader_id(), Some(2));
    assert!(matches!(
        timeout(Duration::from_millis(500), waiting.as_mut()).await,
        Ok(Err(RaftReadIndexError::Unavailable))
    ));
    let retirement = authority_removal(&observation);
    assert_eq!(retirement.authority.node, 1);
    assert_eq!(retirement.authority.leader, None);
    assert_eq!(retirement.authority.term, before.issued.term + 1);
    assert_eq!(retirement.authority.role, RaftRuntimeRole::Follower);
    assert_eq!(
        retirement.changes,
        ReadIndexAuthorityChanges {
            leader_lost: true,
            term: true,
            eligible: true,
            ..ReadIndexAuthorityChanges::default()
        }
    );

    let (fresh, messages) = leader.begin_read_index_observed().unwrap();
    let fresh_observation = fresh.trace_observation().unwrap();
    assert_ne!(fresh.trace_context(), before.context);
    assert_eq!(fresh_observation.snapshot().issued.leader, Some(2));
    cluster.drain_until_idle(messages);
    let proof = timeout(Duration::from_millis(500), fresh.complete())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(fresh_observation.snapshot().context, proof.trace_context());
    assert_eq!(authority_removal(&observation), retirement);
}

#[tokio::test]
async fn a_requester_that_missed_both_transfers_records_the_term_change_alone() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let follower = cluster.node(3);
    let (request, messages) = follower.begin_read_index_observed().unwrap();
    let observation = request.trace_observation().unwrap();
    let before = observation.snapshot();
    let [message] = messages.as_slice() else {
        panic!("a follower must forward one ReadIndex message");
    };
    let message = message.decode().unwrap();
    assert_eq!(message.get_msg_type(), MessageType::MsgReadIndex);
    assert_eq!(&message.entries[0].data[..], before.context.as_slice());
    let filters = cluster.filters();
    filters.isolate(3, [1, 2]);
    cluster.drain_until_idle(messages);
    let mut waiting = pin!(request.complete());
    assert_pending(waiting.as_mut()).await;

    // The requester keeps leader 1 from the old term. The two other voters
    // complete both elections before it receives anything from the new term.
    cluster.request_leadership_transfer(1, 2).unwrap();
    assert_eq!(cluster.leader_id(), Some(2));
    cluster.request_leadership_transfer(2, 1).unwrap();
    assert_eq!(cluster.leader_id(), Some(1));
    assert_eq!(follower.snapshot().term, before.issued.term);
    assert_pending(waiting.as_mut()).await;
    filters.recover();
    cluster.tick_node(1);
    assert!(matches!(
        timeout(Duration::from_millis(500), waiting.as_mut()).await,
        Ok(Err(RaftReadIndexError::Unavailable))
    ));
    let retirement = authority_removal(&observation);
    assert_eq!(retirement.authority.leader, Some(1));
    assert_eq!(retirement.authority.term, before.issued.term + 2);
    assert_eq!(
        retirement.changes,
        ReadIndexAuthorityChanges {
            term: true,
            ..ReadIndexAuthorityChanges::default()
        }
    );
}

#[tokio::test]
async fn a_voter_change_retires_the_read_in_the_same_term_and_epoch() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let leader = cluster.node(1);
    let (request, _held) = leader.begin_read_index_observed().unwrap();
    let observation = request.trace_observation().unwrap();
    let mut waiting = pin!(request.complete());
    assert_pending(waiting.as_mut()).await;

    cluster.propose_remove_voter(1, 3).unwrap();
    assert_eq!(leader.voter_ids().unwrap(), vec![1, 2]);
    assert!(matches!(
        timeout(Duration::from_millis(500), waiting.as_mut()).await,
        Ok(Err(RaftReadIndexError::Unavailable))
    ));
    let issued = observation.snapshot().issued;
    let retirement = authority_removal(&observation);
    assert!(retirement.authority.configuration_index > issued.configuration_index);
    assert_eq!(
        retirement.authority.applied_index,
        retirement.authority.configuration_index
    );
    assert_eq!(
        retirement.changes,
        ReadIndexAuthorityChanges {
            configuration_index: true,
            ..ReadIndexAuthorityChanges::default()
        }
    );
}

#[tokio::test]
async fn a_placement_change_retires_the_read_with_its_real_quorum_reply_held() {
    use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};

    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    cluster.join_member(1, "departing").await.unwrap();
    let leader = cluster.node(1);
    let follower = cluster.node(2);
    let (request, messages) = follower.begin_read_index_observed().unwrap();
    let observation = request.trace_observation().unwrap();
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .to(2)
            .message_type(MessageType::MsgReadIndexResp)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle(messages);
    let held = filters.held();
    let [reply] = held.as_slice() else {
        panic!("expected one held ReadIndex reply");
    };
    let reply = reply.decode().unwrap();
    let before = observation.snapshot();
    assert_eq!(&reply.entries[0].data[..], before.context.as_slice());
    let mut waiting = pin!(request.complete());
    assert_pending(waiting.as_mut()).await;

    let departing = ClusterNodeId::from("departing");
    let mut leave = pin!(leader.leave(&departing, ClusterGeneration::new(1)));
    assert_pending(leave.as_mut()).await;
    cluster.drain_until_idle(leader.take_outbound_messages());
    timeout(Duration::from_millis(500), leave.as_mut())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert!(matches!(
        timeout(Duration::from_millis(500), waiting.as_mut()).await,
        Ok(Err(RaftReadIndexError::Unavailable))
    ));
    let retirement = authority_removal(&observation);
    assert!(retirement.authority.epoch > before.issued.epoch);
    assert_eq!(
        retirement.changes,
        ReadIndexAuthorityChanges {
            epoch: true,
            ..ReadIndexAuthorityChanges::default()
        }
    );

    filters.recover();
    cluster.drain_until_idle(filters.release_held());
    assert_eq!(authority_removal(&observation), retirement);
}

#[tokio::test(start_paused = true)]
async fn caller_drop_timeout_and_quorum_completion_remain_distinct() {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    let follower = cluster.node(2);
    let (plain, _) = follower.begin_read_index().unwrap();
    assert!(plain.trace_observation().is_none());
    drop(plain);

    let (request, delayed) = follower.begin_read_index_observed().unwrap();
    let (timed, timed_delayed) = follower.begin_read_index_observed().unwrap();
    let dropped_obs = request.trace_observation().unwrap();
    let timed_obs = timed.trace_observation().unwrap();
    assert_ne!(dropped_obs.snapshot().context, timed_obs.snapshot().context);
    {
        let mut waiting = pin!(request.complete());
        assert_pending(waiting.as_mut()).await;
    }
    assert!(timeout(Duration::from_millis(500), timed.complete())
        .await
        .is_err());
    timed_obs.mark_caller_timeout();
    cluster.drain_until_idle(delayed.into_iter().chain(timed_delayed));
    for (observation, caller) in [
        (&dropped_obs, ReadIndexCallerOutcome::Dropped),
        (&timed_obs, ReadIndexCallerOutcome::TimedOut),
    ] {
        let diagnostic = observation.snapshot();
        assert_eq!(diagnostic.caller, caller);
        let retirement = diagnostic.retired.unwrap();
        assert_eq!(retirement.reason, ReadIndexRetirementReason::CallerDropped);
        assert_eq!(retirement.read_state_index, None);
        assert_eq!(retirement.changes, ReadIndexAuthorityChanges::default());
    }

    let (request, outbound) = follower.begin_read_index_observed().unwrap();
    let observation = request.trace_observation().unwrap();
    cluster.drain_until_idle(outbound);
    let proof = timeout(Duration::from_millis(500), request.complete())
        .await
        .unwrap()
        .unwrap();
    let diagnostic = observation.snapshot();
    assert_eq!(diagnostic.context, proof.trace_context());
    assert_eq!(diagnostic.caller, ReadIndexCallerOutcome::Completed);
    let retirement = diagnostic.retired.unwrap();
    assert_eq!(
        retirement.reason,
        ReadIndexRetirementReason::Applied { delivered: true }
    );
    assert_eq!(retirement.changes, ReadIndexAuthorityChanges::default());
    proof
        .with_snapshot(|_, index| {
            assert_eq!(retirement.read_state_index, Some(index));
            assert!(retirement.authority.applied_index >= index.get());
        })
        .unwrap();
}

#[tokio::test]
async fn an_immediate_read_is_observable_even_if_the_caller_drops_the_ready_result() {
    let authoritative = RaftMetadataRuntime::single_node("plan010-immediate", 1).unwrap();
    let (request, outbound) = authoritative.begin_read_index_observed().unwrap();
    assert!(outbound.is_empty());
    let observation = request.trace_observation().unwrap();
    let before_drop = observation.snapshot();
    let retirement = before_drop.retired.unwrap();
    assert_eq!(
        retirement.reason,
        ReadIndexRetirementReason::Applied { delivered: true }
    );
    assert_eq!(before_drop.caller, ReadIndexCallerOutcome::Pending);
    drop(request);
    let after_drop = observation.snapshot();
    assert_eq!(after_drop.caller, ReadIndexCallerOutcome::Dropped);
    assert_eq!(after_drop.retired, Some(retirement));
}
