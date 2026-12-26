use super::*;

#[tokio::test(start_paused = true)]
async fn bind_append_before_quorum_then_recheck_the_same_entry_after_transition() {
    for transfer in [false, true] {
        let (mut cluster, first, assignment, spare) = setup(1).await;
        let leader = cluster.node(1);
        let before = leader.snapshot();
        let prefix = next(first);
        let ready = |view: &RaftPartitionSnapshot| {
            roles(view, prefix.partition).as_ref() == Some(&assignment)
        };
        let ((), fence) = proof(&mut cluster, &leader)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        let probe = fence
            .propose_for_leader_probe(prefix, Some(first), false, ready)
            .unwrap();
        let index = before.applied_index + 1;
        assert_eq!(probe.leader_append_index(), Some(index));
        assert_eq!(leader.snapshot().commit_index, before.applied_index);
        assert_eq!(applied_count(&leader, prefix), 0);
        let messages = leader.take_outbound_messages();
        assert!(messages.iter().any(|m| m
            .decode()
            .unwrap()
            .entries
            .iter()
            .any(|e| e.index == index && e.term == before.term && carries_prefix(e, prefix))));
        cluster.drain_until_idle(messages);
        cluster.tick_node(1);
        for id in VOTERS {
            assert_eq!(applied_count(&cluster.node(id), prefix), 1);
        }
        leave(&mut cluster, 1, &spare).await;
        if transfer {
            cluster.request_leadership_transfer(1, 2).unwrap();
            cluster.tick_node(2);
            assert_eq!(leader.leader_id(), Some(2));
            assert!(leader.snapshot().term > before.term);
        }
        let fresh = proof(&mut cluster, &leader).await;
        let result = probe.matching_leader_entry(fresh, ready);
        eprintln!(
            "PLAN007 leader before={} appended={index} transfer={transfer} matched={result:?}",
            before.applied_index
        );
        assert_eq!(result, (!transfer).then_some(index));
    }
}

#[tokio::test(start_paused = true)]
async fn exclude_follower_reuse_suffix_and_duplicate() {
    for case in ["follower", "reused", "suffix", "duplicate"] {
        let id = if case == "follower" { 2 } else { 1 };
        let (mut cluster, first, assignment, _) = setup(id).await;
        let owner = cluster.node(id);
        let ((), fence) = proof(&mut cluster, &owner)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        let mut prefix = next(first);
        if case == "suffix" {
            owner.propose_value_prefix(prefix).unwrap();
            assert!(!owner.take_outbound_messages().is_empty());
        }
        if case == "duplicate" {
            // Synthetic command ID reuse. The ID contains partition and digest only.
            prefix.digest = first.digest;
        }
        let last = || owner.log_compaction_observation().unwrap().last_log_index;
        let before = last();
        assert_eq!(
            before,
            owner.snapshot().commit_index + u64::from(case == "suffix")
        );
        let mut checked = false;
        let result =
            fence.propose_for_leader_probe(prefix, Some(first), case == "reused", |view| {
                checked = true;
                roles(view, prefix.partition).as_ref() == Some(&assignment)
            });
        assert!(result.is_err(), "{case}");
        assert_eq!(checked, case == "duplicate");
        assert_eq!(before, last());
        assert!(owner.take_outbound_messages().is_empty());
        assert_eq!(
            owner.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
            first
        );
        eprintln!("PLAN007 excluded={case} last={before} entered_proposal={checked}");
    }
}
