use super::*;
use hydracache::ClusterEndpoints;
use raft::eraftpb::ConfChangeTransition;
use raft::ProgressState;

fn candidate(id: u64) -> ClusterCandidate {
    ClusterCandidate::member(format!("member-{id}"))
        .generation(ClusterGeneration::new(1))
        .endpoints(ClusterEndpoints::new().control("127.0.0.1:7000"))
}

fn reachable(ids: &[u64]) -> BTreeMap<u64, RaftDrainCandidate> {
    ids.iter()
        .map(|&id| {
            let member = candidate(id);
            (
                id,
                RaftDrainCandidate {
                    node_id: member.node_id,
                    endpoint: member.endpoints.control.unwrap(),
                    liveness: RaftDrainLiveness::Live(member.generation),
                },
            )
        })
        .collect()
}

fn leader() -> RaftMetadataRuntime {
    let runtime = RaftMetadataRuntime::with_config(RaftMetadataRuntimeConfig::multi_voter(
        "drain-handoff",
        1,
        [1, 2, 3],
    ))
    .unwrap();
    for id in [1, 2, 3] {
        runtime.cluster.join_member(candidate(id)).unwrap();
    }
    elect(&runtime);
    runtime
}

fn elect(runtime: &RaftMetadataRuntime) {
    let mut state = runtime.raft.lock().unwrap();
    let raft = &mut state.raw_node.raft;
    raft.become_follower(raft.term, raft::INVALID_ID);
    raft.become_candidate();
    raft.become_leader();
    state.drain_ready().unwrap();
}

fn append(runtime: &RaftMetadataRuntime) -> u64 {
    let mut state = runtime.raft.lock().unwrap();
    state.raw_node.propose(Vec::new(), Vec::new()).unwrap();
    state.drain_ready().unwrap();
    state.raw_node.raft.raft_log.last_index()
}

fn acknowledge(
    runtime: &RaftMetadataRuntime,
    from: u64,
    term: u64,
    index: u64,
) -> Vec<RaftWireMessage> {
    let mut response = RaftMessage {
        from,
        to: 1,
        term,
        index,
        ..RaftMessage::default()
    };
    response.set_msg_type(MessageType::MsgAppendResponse);
    runtime
        .step(RaftWireMessage::encode(&response).unwrap())
        .unwrap()
}

fn assert_packet(messages: &[RaftWireMessage], to: u64, kind: MessageType) {
    assert!(messages
        .iter()
        .any(|wire| wire.to == to && wire.decode().unwrap().get_msg_type() == kind));
}

#[test]
fn f1c_equal_progress_uses_lowest_remote_id() {
    let runtime = leader();
    let log = runtime.snapshot();
    for id in [3, 2] {
        acknowledge(&runtime, id, log.term, log.last_log_index);
    }
    let (to, messages) = runtime
        .transfer_leadership_for_drain(&reachable(&[3, 1, 2]))
        .unwrap()
        .unwrap();
    assert_eq!(to, 2);
    assert_packet(&messages, 2, MessageType::MsgTimeoutNow);
}

#[test]
fn f1c_both_behind_use_highest_match_and_wait_for_current_ack() {
    let runtime = leader();
    let candidates = reachable(&[2, 3]);
    let initial = runtime.snapshot();
    acknowledge(&runtime, 3, initial.term, initial.last_log_index);
    append(&runtime);
    let last = append(&runtime);
    let (to, messages) = runtime
        .transfer_leadership_for_drain(&candidates)
        .unwrap()
        .unwrap();
    assert_eq!(to, 3);
    assert_packet(&messages, 3, MessageType::MsgAppend);
    assert!(messages
        .iter()
        .all(|wire| { wire.decode().unwrap().get_msg_type() != MessageType::MsgTimeoutNow }));
    let messages = acknowledge(&runtime, to, initial.term, last);
    assert_packet(&messages, 3, MessageType::MsgTimeoutNow);
}

#[test]
fn f1c_old_term_ack_does_not_make_previous_match_ready() {
    let runtime = leader();
    let old = runtime.snapshot();
    acknowledge(&runtime, 2, old.term, old.last_log_index);
    elect(&runtime);
    let current = runtime.snapshot();
    assert!(current.term > old.term);
    acknowledge(&runtime, 2, old.term, old.last_log_index);
    {
        let state = runtime.raft.lock().unwrap();
        assert_eq!(state.raw_node.raft.prs().get(2).unwrap().matched, 0);
    }
    acknowledge(&runtime, 3, current.term, current.last_log_index);
    let (to, messages) = runtime
        .transfer_leadership_for_drain(&reachable(&[2, 3]))
        .unwrap()
        .unwrap();
    assert_eq!(to, 3);
    assert_packet(&messages, 3, MessageType::MsgTimeoutNow);
}

#[test]
fn f1c_rechecks_last_index_after_reachability_sample() {
    let runtime = leader();
    let before = runtime.snapshot();
    acknowledge(&runtime, 2, before.term, before.last_log_index);
    let candidates = reachable(&[2, 3]);
    let last = append(&runtime);
    assert_eq!(last, before.last_log_index + 1);
    acknowledge(&runtime, 3, before.term, last);
    let (to, messages) = runtime
        .transfer_leadership_for_drain(&candidates)
        .unwrap()
        .unwrap();
    assert_eq!(to, 3);
    assert_packet(&messages, 3, MessageType::MsgTimeoutNow);
}

#[test]
fn f1c_recent_activity_does_not_override_server_reachability() {
    let runtime = leader();
    let log = runtime.snapshot();
    acknowledge(&runtime, 3, log.term, log.last_log_index);
    {
        let state = runtime.raft.lock().unwrap();
        assert!(state.raw_node.raft.prs().get(3).unwrap().recent_active);
    }
    let (to, _) = runtime
        .transfer_leadership_for_drain(&reachable(&[2]))
        .unwrap()
        .unwrap();
    assert_eq!(to, 2);
}

#[test]
fn f1c_rejects_all_three_snapshot_conditions() {
    for mark in [
        |progress: &mut raft::Progress| progress.state = ProgressState::Snapshot,
        |progress: &mut raft::Progress| progress.pending_snapshot = 1,
        |progress: &mut raft::Progress| progress.pending_request_snapshot = 1,
    ] {
        let runtime = leader();
        let log = runtime.snapshot();
        acknowledge(&runtime, 2, log.term, log.last_log_index);
        acknowledge(&runtime, 3, log.term, log.last_log_index);
        {
            let mut state = runtime.raft.lock().unwrap();
            mark(state.raw_node.raft.mut_prs().get_mut(2).unwrap());
        }
        let (to, messages) = runtime
            .transfer_leadership_for_drain(&reachable(&[2, 3]))
            .unwrap()
            .unwrap();
        assert_eq!(to, 3);
        assert_packet(&messages, 3, MessageType::MsgTimeoutNow);
    }
}

#[test]
fn f1c_rejects_learner_even_with_best_match() {
    let runtime = leader();
    runtime.cluster.join_member(candidate(4)).unwrap();
    let log = runtime.snapshot();
    {
        let mut state = runtime.raft.lock().unwrap();
        let mut change = ConfChange {
            node_id: 4,
            ..ConfChange::default()
        };
        change.set_change_type(ConfChangeType::AddLearnerNode);
        state.raw_node.apply_conf_change(&change).unwrap();
    }
    acknowledge(&runtime, 4, log.term, log.last_log_index);
    acknowledge(&runtime, 2, log.term, log.last_log_index);
    append(&runtime);
    let log = runtime.snapshot();
    acknowledge(&runtime, 4, log.term, log.last_log_index);
    let (to, _) = runtime
        .transfer_leadership_for_drain(&reachable(&[2, 4]))
        .unwrap()
        .unwrap();
    assert_eq!(to, 2);
}

#[test]
fn f1c_requires_current_member_generation_and_endpoint() {
    let runtime = leader();
    let mut candidates = reachable(&[2]);
    runtime
        .cluster
        .join_member(candidate(2).generation(ClusterGeneration::new(2)))
        .unwrap();
    assert!(runtime
        .transfer_leadership_for_drain(&candidates)
        .unwrap()
        .is_none());
    let updated = candidates.get_mut(&2).unwrap();
    updated.liveness = RaftDrainLiveness::Live(ClusterGeneration::new(2));
    updated.endpoint.clear();
    assert!(runtime
        .transfer_leadership_for_drain(&candidates)
        .unwrap()
        .is_none());
    candidates.get_mut(&2).unwrap().endpoint = "127.0.0.1:7000".into();
    runtime
        .cluster
        .leave(&candidate(2).node_id, ClusterGeneration::new(2))
        .unwrap();
    assert!(runtime
        .transfer_leadership_for_drain(&candidates)
        .unwrap()
        .is_none());
    assert!(runtime
        .transfer_leadership_for_drain(&reachable(&[1]))
        .unwrap()
        .is_none());
}

#[test]
fn f1c_uses_transport_address_when_applied_address_differs() {
    let runtime = leader();
    let log = runtime.snapshot();
    acknowledge(&runtime, 2, log.term, log.last_log_index);
    let mut candidates = reachable(&[2]);
    candidates.get_mut(&2).unwrap().endpoint = "member-2.example:7000".into();
    let (to, messages) = runtime
        .transfer_leadership_for_drain(&candidates)
        .unwrap()
        .expect("applied member with a different address should remain eligible");
    assert_eq!(to, 2);
    assert_packet(&messages, 2, MessageType::MsgTimeoutNow);
}

#[test]
fn f1c_waits_during_pending_joint_and_active_transfer() {
    let runtime = leader();
    let log = runtime.snapshot();
    acknowledge(&runtime, 2, log.term, log.last_log_index);
    let candidates = reachable(&[2, 3]);
    {
        let mut state = runtime.raft.lock().unwrap();
        state.raw_node.raft.pending_conf_index = log.last_log_index + 1;
    }
    assert!(runtime
        .transfer_leadership_for_drain(&candidates)
        .unwrap()
        .is_none());
    {
        let mut state = runtime.raft.lock().unwrap();
        state.raw_node.raft.pending_conf_index = 0;
        let mut joint = ConfChangeV2::default();
        joint.set_transition(ConfChangeTransition::Explicit);
        let mut add = raft::eraftpb::ConfChangeSingle {
            node_id: 4,
            ..Default::default()
        };
        add.set_change_type(ConfChangeType::AddNode);
        joint.changes.push(add);
        state.raw_node.apply_conf_change(&joint).unwrap();
    }
    assert!(runtime
        .transfer_leadership_for_drain(&candidates)
        .unwrap()
        .is_none());
    {
        let mut state = runtime.raft.lock().unwrap();
        state
            .raw_node
            .apply_conf_change(&ConfChangeV2::default())
            .unwrap();
    }
    assert_eq!(
        runtime
            .transfer_leadership_for_drain(&candidates)
            .unwrap()
            .unwrap()
            .0,
        2
    );
    assert!(runtime
        .transfer_leadership_for_drain(&reachable(&[3]))
        .unwrap()
        .is_none());
}
