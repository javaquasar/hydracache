use std::future::Future;
use std::pin::Pin;

use hydracache::PartitionReplicaRepair;
use hydracache_cluster_testkit::RuntimeRaftCluster;
use tokio::sync::mpsc::UnboundedReceiver;

use super::route_fixture::{start_wave, Group};
use super::*;
use crate::imap_hc2_route::RoutedValueBackend;

#[path = "imap_put_confirmation_proof_tests.rs"]
pub(in crate::imap_value_plane::tests) mod proof;
#[path = "imap_put_confirmation_transition_tests.rs"]
mod transitions;

#[path = "imap_put_continuation_tests.rs"]
mod continuation;

#[cfg(feature = "od7-read-trace")]
use super::super::put_path;

async fn drive<F: Future>(
    cluster: &mut RuntimeRaftCluster,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    mut operation: Pin<&mut F>,
) -> F::Output {
    loop {
        tokio::select! {
            biased;
            result = &mut operation => return result,
            message = messages.recv() => cluster.drain_until_idle([message.unwrap()]),
        }
    }
}

fn assert_single_prefix_proposal(cluster: &RuntimeRaftCluster, prefix: PartitionValuePrefix) {
    let command = hydracache::RaftMetadataCommand::CommitValuePrefix(prefix);
    let mut proposals = Vec::new();
    for voter in cluster.node_ids() {
        let raft = cluster.node(voter);
        let envelopes = raft.command_envelopes();
        let mut applied = envelopes.iter().filter(|entry| entry.command == command);
        let entry = applied
            .next()
            .unwrap_or_else(|| panic!("voter {voter} did not record the committed {prefix:?}"));
        assert!(
            applied.next().is_none(),
            "voter {voter} applied {prefix:?} twice"
        );
        proposals.extend(
            raft.command_results()
                .into_iter()
                .filter(|result| result.command_id == entry.command_id)
                .map(|result| (voter, result)),
        );
    }
    // The result list includes Duplicate even when the applied history is unchanged.
    assert_eq!(
        proposals.len(),
        1,
        "proposals for {prefix:?}: {proposals:?}"
    );
    assert_ne!(
        proposals[0].1.status,
        hydracache_cluster_raft::RaftCommandStatus::Duplicate
    );
}

#[tokio::test(start_paused = true)]
async fn plan020_disjoint_transitions_confirm_exact_put() {
    let mut replies = Vec::new();
    for (leader, dispatch) in [(false, false), (true, false), (false, true), (true, true)] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        if leader {
            cluster.request_leadership_transfer(1, 2).unwrap();
            cluster.tick_node(2);
        }
        assert_eq!(cluster.leader_id(), Some(if leader { 2 } else { 1 }));
        let raft = backend.raft.clone();
        let before = raft.partition_snapshot().unwrap();
        let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
        let seeded = backend.write_at_proven(
            "tenant",
            &seed,
            1024,
            Instant::now() + WRITE_WAIT,
            Some(before.epoch),
        );
        let (stored, _) = drive(&mut cluster, &mut messages, std::pin::pin!(seeded))
            .await
            .unwrap();
        assert_eq!(stored, ClientResponse::Stored);
        cluster.tick_node(cluster.leader_id().unwrap());
        let before = raft.partition_snapshot().unwrap();
        let prior = before.value_prefixes[&fixture.partition];
        let place = fixture.owner.placement(&before, fixture.partition).unwrap();
        let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
        let envelope = ClientRequestEnvelope::new("confirm", put(b"next"));
        let deadline = Instant::now() + WRITE_WAIT;
        let profile = deadline_profile();
        let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
        let backend = Arc::new(backend);
        let routed = Arc::new(RoutedValueBackend::new(backend.clone(), profile, 1024));
        let dispatcher = ClientSurfaceDispatcher::from_backend(Default::default(), routed).unwrap();
        let attempt = async {
            if dispatch {
                dispatcher
                    .dispatch_verified_request_with_deadline(&identity, envelope, Some(deadline))
                    .await
                    .result
                    .map(|response| (response, None))
            } else {
                backend
                    .write_at_proven("tenant", &envelope, 1024, deadline, Some(before.epoch))
                    .await
            }
        };
        let mut attempt = std::pin::pin!(attempt);
        let prefix = loop {
            tokio::select! {
                biased;
                result = &mut attempt => panic!("completed before proposal checkpoint: {result:?}"),
                prefix = &mut proposed => break prefix.unwrap(),
                message = messages.recv() => cluster.drain_until_idle([message.unwrap()]),
            }
        };
        cluster.drain_until_idle(raft.take_outbound_messages());
        cluster.tick_node(cluster.leader_id().unwrap());
        for id in 1..=3 {
            let view = cluster.node(id).partition_snapshot().unwrap();
            assert_eq!(view.value_prefixes[&fixture.partition], prefix);
            assert_eq!(view.applied_index, view.commit_index);
        }
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let view = raft.partition_snapshot().unwrap();
        let current = fixture.owner.placement(&view, fixture.partition).unwrap();
        assert_eq!(
            (current.primary, current.backups),
            (place.primary, place.backups)
        );
        assert_eq!(prefix.epoch, before.epoch);
        assert_eq!(
            (prefix.version, prefix.previous),
            (prior.version + 1, prior.digest)
        );
        assert_eq!(view.value_prefixes[&fixture.partition], prefix);
        let backup = &fixture.transport.replicas[0];
        let acks = fixture.transport.acks.lock().unwrap().clone();
        assert_eq!(acks.len(), 2);
        assert_eq!(
            acks[1],
            ReplicaApplyAck {
                version: acks[0].version,
                replica: backup.local.clone(),
                prefix,
            }
        );
        let echo = ReplicaPrefix {
            target: backup.local.clone(),
            epoch: view.epoch,
            partition: fixture.partition,
            required: Some(prefix),
            wave: None,
        };
        assert_eq!(fixture.transport.probe(echo.clone()).await.unwrap(), echo);
        let owner_image = fixture
            .owner
            .assert_put_history(prefix, &[b"seed", b"next"]);
        let backup_image = backup.assert_put_history(prefix, &[b"seed", b"next"]);
        assert_eq!(owner_image, backup_image);
        assert!(Instant::now() < deadline);
        release.send(()).unwrap();
        let reply = drive(&mut cluster, &mut messages, attempt.as_mut()).await;
        assert!(Instant::now() < deadline);
        let expected = Ok((ClientResponse::Stored, (!dispatch).then_some(prefix.into())));
        eprintln!(
            "leader={leader} dispatch={dispatch} prior={prior:?} P={prefix:?} F={:?} applied={} remaining={:?} acks={acks:?} image={owner_image:02x?} reply={reply:?}",
            view.epoch, view.applied_index, deadline - Instant::now(),
        );
        let (ns, key) = parts();
        let request = ClientRequest::Get { ns, key };
        let read = backend
            .read
            .read_at_proven("tenant", &request, deadline, Some(view.epoch));
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(read)).await,
            Ok((
                ClientResponse::Value {
                    value: Some(b"next".to_vec())
                },
                prefix.into()
            )),
        );
        assert_eq!(
            (fixture.owner.owner_applies(), backup.replica_applies()),
            (2, 2)
        );
        assert_single_prefix_proposal(&cluster, prefix);
        replies.push((reply, expected));
    }
    for (reply, expected) in replies {
        assert_eq!(reply, expected);
    }
}

#[tokio::test]
async fn plan020_probe_checks_sender_and_placement() {
    for assignment in ["natural", "promoted", "repair_only"] {
        let fixture = Fixture::new(1).await;
        let raft = &fixture.backend.raft;
        let view = raft.partition_snapshot().unwrap();
        let partition = fixture.partition;
        let owner = fixture.owner.clone();
        let backup = fixture.transport.replicas[0].clone();
        let new_epoch = ClusterEpoch::new(view.epoch.value() + 1);
        let (owner, backup) = match assignment {
            "promoted" => {
                raft.propose_value_promotion(hydracache::PartitionPromotion {
                    partition,
                    old_epoch: view.epoch,
                    new_epoch,
                    old_owner: owner.local.clone(),
                    new_owner: backup.local.clone(),
                    backups: vec![owner.local.clone()],
                    required: None,
                    wave: None,
                })
                .unwrap();
                (backup, owner)
            }
            "repair_only" => {
                let spare = view
                    .members
                    .iter()
                    .find(|member| {
                        member.node_id != owner.local.node && member.node_id != backup.local.node
                    })
                    .unwrap();
                let target = PartitionMember {
                    node: spare.node_id.clone(),
                    generation: spare.generation,
                };
                raft.propose_value_repair(PartitionReplicaRepair {
                    partition,
                    old_epoch: view.epoch,
                    new_epoch,
                    owner: owner.local.clone(),
                    replaced: backup.local.clone(),
                    target: target.clone(),
                    required: None,
                    snapshot_digest: [5; 32],
                    prior_backups: Some(vec![backup.local.clone()]),
                    wave: None,
                })
                .unwrap();
                let replacement = replica(target, owner.replication, scope);
                (owner, replacement)
            }
            _ => (owner, backup),
        };
        let view = raft.partition_snapshot().unwrap();
        assert_eq!(
            view.value_promotions.contains_key(&partition),
            assignment == "promoted"
        );
        assert_eq!(
            view.value_repairs.contains_key(&partition),
            assignment == "repair_only"
        );
        let fixture = Fixture::assemble(
            raft.clone(),
            owner,
            vec![backup.clone()],
            partition,
            fixture.clock.clone(),
        );
        let request = ReplicaPrefix {
            target: backup.local.clone(),
            epoch: view.epoch,
            partition,
            required: None,
            wave: None,
        };
        assert_eq!(
            fixture.transport.probe(request.clone()).await.unwrap(),
            request
        );
        assert!(fixture
            .transport
            .prove_from(backup.local.node.as_str(), request)
            .is_err());
    }
}
