use hydracache_server::IMapReplicaDigest;

pub(super) fn survivor_candidates(initial: [u8; 2], complete: bool) -> Vec<[u8; 2]> {
    let [owner, backup] = initial;
    let mut candidates = vec![initial];
    if complete {
        candidates.push([backup, owner]);
    }
    candidates
}

pub(super) fn verified_image(
    copies: [Option<&IMapReplicaDigest>; 2],
    before: &IMapReplicaDigest,
    version: u64,
    unchanged: bool,
) -> bool {
    let [Some(owner), Some(backup)] = copies else {
        return false;
    };
    owner.primary
        && !backup.primary
        && owner.member != backup.member
        && owner.topology_epoch == backup.topology_epoch
        // Ownership may move only under a newer epoch.
        && (owner.member == before.member || owner.topology_epoch > before.topology_epoch)
        && owner.prefix == backup.prefix
        && owner.image_sha256 == backup.image_sha256
        && owner.rows == backup.rows
        && owner.retained_outcomes == backup.retained_outcomes
        && owner.prefix.version == version
        && owner.rows == before.rows
        && owner.retained_outcomes == before.retained_outcomes
        && (!unchanged
            || (owner.prefix == before.prefix && owner.image_sha256 == before.image_sha256))
}

mod tests {
    use super::*;
    use hydracache::{
        ClusterEpoch, ClusterGeneration, ClusterNodeId, PartitionId, PartitionReplicaIdentity,
        PartitionValuePrefix,
    };

    fn image(slot: u8, primary: bool) -> IMapReplicaDigest {
        IMapReplicaDigest {
            schema_version: 1,
            member: PartitionReplicaIdentity {
                node: ClusterNodeId::new(format!("member-{slot}")),
                generation: ClusterGeneration::new(1),
            },
            topology_epoch: 8,
            primary,
            prefix: PartitionValuePrefix {
                partition: PartitionId::new(78),
                epoch: ClusterEpoch::new(7),
                version: 1,
                previous: [0; 32],
                digest: [1; 32],
            },
            image_sha256: [2; 32],
            rows: 1,
            retained_outcomes: 1,
        }
    }

    fn decide(
        initial: [u8; 2],
        complete: bool,
        copies: &[Option<IMapReplicaDigest>; 2],
        version: u64,
        unchanged: bool,
    ) -> Option<[u8; 2]> {
        let before = image(initial[0], true);
        survivor_candidates(initial, complete)
            .into_iter()
            .find(|slots| {
                let ordered = slots.map(|slot| copies[usize::from(slot - 1)].as_ref());
                verified_image(ordered, &before, version, unchanged)
            })
    }

    #[test]
    fn plan027_w1_roles_unchanged() {
        let copies = [Some(image(1, true)), Some(image(2, false))];
        assert_eq!(decide([1, 2], true, &copies, 1, true), Some([1, 2]));
        assert_eq!(decide([1, 2], false, &copies, 1, true), Some([1, 2]));
    }

    #[test]
    fn plan027_w1_writer_roles_swapped() {
        let mut owner = image(1, true);
        let mut backup = image(2, false);
        for copy in [&mut owner, &mut backup] {
            copy.topology_epoch += 1;
            copy.prefix.version += 1;
            copy.image_sha256 = [3; 32];
        }
        let copies = [Some(owner), Some(backup)];
        assert_eq!(decide([2, 1], true, &copies, 2, false), Some([1, 2]));
    }

    #[test]
    fn plan027_w1_ranking_roles_swapped() {
        let mut copies = [Some(image(1, false)), Some(image(2, true))];
        for copy in copies.iter_mut().flatten() {
            copy.topology_epoch += 1;
        }
        assert_eq!(decide([1, 2], true, &copies, 1, true), Some([2, 1]));
        assert_eq!(decide([1, 2], false, &copies, 1, true), None);
    }

    #[test]
    fn plan027_w1_refuses_a_new_owner_in_the_old_epoch() {
        for (version, unchanged) in [(2, false), (1, true)] {
            for (epoch, expected) in [(7, None), (8, None), (9, Some([2, 1]))] {
                let mut copies = [Some(image(1, false)), Some(image(2, true))];
                for copy in copies.iter_mut().flatten() {
                    copy.topology_epoch = epoch;
                    copy.prefix.version = version;
                }
                assert_eq!(decide([1, 2], true, &copies, version, unchanged), expected);
            }
        }
    }

    #[test]
    fn plan027_w1_refuses_two_owners() {
        let copies = [Some(image(1, true)), Some(image(2, true))];
        assert_eq!(decide([1, 2], true, &copies, 1, true), None);
    }

    #[test]
    fn plan027_w1_refuses_different_epochs() {
        let mut backup = image(2, false);
        backup.topology_epoch += 1;
        let copies = [Some(image(1, true)), Some(backup)];
        assert_eq!(decide([1, 2], true, &copies, 1, true), None);
    }

    #[test]
    fn plan027_w1_refuses_missing_backup() {
        let copies = [Some(image(1, true)), None];
        assert_eq!(decide([1, 2], true, &copies, 1, true), None);
    }

    #[test]
    fn plan027_w1_refuses_changed_idle_writer_image_or_prefix() {
        for (prefix_digest, image_sha256) in [([1; 32], [3; 32]), ([3; 32], [2; 32])] {
            let mut owner = image(1, true);
            let mut backup = image(2, false);
            for copy in [&mut owner, &mut backup] {
                copy.prefix.digest = prefix_digest;
                copy.image_sha256 = image_sha256;
            }
            assert_eq!(
                decide([1, 2], true, &[Some(owner), Some(backup)], 1, true),
                None
            );
        }
    }

    #[test]
    fn plan027_w1_refuses_nonidentical_copies() {
        let mut backup = image(2, false);
        backup.image_sha256 = [3; 32];
        assert_eq!(
            decide(
                [1, 2],
                true,
                &[Some(image(1, true)), Some(backup)],
                1,
                false
            ),
            None
        );
    }
}

#[test]
fn tester_w1_image_matrix() {
    use hydracache::{
        ClusterEpoch, ClusterGeneration, ClusterNodeId, PartitionId, PartitionReplicaIdentity,
        PartitionValuePrefix,
    };

    let before = IMapReplicaDigest {
        schema_version: 1,
        member: PartitionReplicaIdentity {
            node: ClusterNodeId::new("tester-initial"),
            generation: ClusterGeneration::new(4),
        },
        topology_epoch: 31,
        primary: true,
        prefix: PartitionValuePrefix {
            partition: PartitionId::new(19),
            epoch: ClusterEpoch::new(30),
            version: 17,
            previous: [11; 32],
            digest: [12; 32],
        },
        image_sha256: [13; 32],
        rows: 5,
        retained_outcomes: 7,
    };

    let copy = |base: &IMapReplicaDigest| IMapReplicaDigest {
        member: base.member.clone(),
        ..*base
    };
    let mut promoted = copy(&before);
    promoted.member.node = ClusterNodeId::new("tester-promoted");
    promoted.member.generation = ClusterGeneration::new(8);
    promoted.topology_epoch = 33;
    let mut demoted = copy(&before);
    demoted.topology_epoch = 33;
    demoted.primary = false;

    for (kind, version, unchanged) in [("writer", 18, false), ("ranking", 17, true)] {
        let mut first = copy(&promoted);
        let mut second = copy(&demoted);
        first.prefix.version = version;
        second.prefix.version = version;
        if !unchanged {
            first.image_sha256 = [14; 32];
            second.image_sha256 = [14; 32];
        }
        let by_slot = [&first, &second];
        let winner = |complete| {
            survivor_candidates([2, 1], complete)
                .into_iter()
                .find(|slots| {
                    verified_image(
                        slots.map(|slot| Some(by_slot[usize::from(slot - 1)])),
                        &before,
                        version,
                        unchanged,
                    )
                })
        };
        assert_eq!(winner(true), Some([1, 2]), "{kind}");
        assert_eq!(winner(false), None, "{kind}");
    }

    assert!(!verified_image([Some(&promoted), None], &before, 17, true));
    for case in [
        "two owners",
        "different epochs",
        "idle image",
        "rows lost",
        "rollback",
        "two backups",
        "same incarnation",
        "ahead",
        "outcomes lost",
        "active prefix",
    ] {
        let mut first = copy(&promoted);
        let mut second = copy(&demoted);
        let unchanged = match case {
            "two owners" => {
                second.primary = true;
                true
            }
            "different epochs" => {
                second.topology_epoch -= 1;
                true
            }
            "idle image" => {
                first.image_sha256 = [21; 32];
                second.image_sha256 = [21; 32];
                true
            }
            "rows lost" => {
                first.rows -= 1;
                second.rows -= 1;
                false
            }
            "rollback" => {
                first.prefix.version -= 1;
                second.prefix.version -= 1;
                false
            }
            "two backups" => {
                first.primary = false;
                true
            }
            "same incarnation" => {
                second.member = first.member.clone();
                true
            }
            "ahead" => {
                first.prefix.version += 1;
                second.prefix.version += 1;
                false
            }
            "outcomes lost" => {
                first.retained_outcomes -= 1;
                second.retained_outcomes -= 1;
                false
            }
            "active prefix" => {
                second.prefix.previous = [22; 32];
                false
            }
            _ => unreachable!(),
        };
        let accepted = verified_image([Some(&first), Some(&second)], &before, 17, unchanged);
        assert!(!accepted, "{case}");
    }
}
