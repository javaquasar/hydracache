use std::{future::Future, time::Duration};

use bytes::Bytes;
use hydracache_client_hc2::{CacheValue, ClientError};
use hydracache_server::IMapReplicaDigest;
use serde::{Deserialize, Serialize};
use tokio::time::{error::Elapsed, sleep_until, timeout_at, Instant};

use super::sha256_hex;

#[cfg(feature = "od7-read-trace")]
#[path = "imap_m3_read_evidence.rs"]
pub(super) mod read_evidence;

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields, tag = "outcome", rename_all = "snake_case")]
pub(super) enum ReadResult {
    Value {
        value_sha256: String,
        ttl_none: bool,
    },
    Missing {
        missing: bool,
    },
    SdkError {
        error_code: String,
        error: String,
    },
    LocalTimeout {
        error: String,
    },
}

#[derive(Debug, Deserialize, Serialize)]
pub(super) struct ReadObservation {
    partition: u32,
    ingress_slot: u8,
    attempt: u32,
    matches: bool,
    result: ReadResult,
}

impl ReadObservation {
    pub(super) fn new(
        partition: u32,
        ingress_slot: u8,
        attempt: u32,
        expected: &Bytes,
        read: Result<Result<Option<CacheValue>, ClientError>, Elapsed>,
    ) -> Self {
        let (matches, result) = match read {
            Ok(Ok(Some(entry))) => (
                entry.value == *expected && entry.expires_at.is_none(),
                ReadResult::Value {
                    value_sha256: sha256_hex(&entry.value),
                    ttl_none: entry.expires_at.is_none(),
                },
            ),
            Ok(Ok(None)) => (false, ReadResult::Missing { missing: true }),
            Ok(Err(error)) => (
                false,
                ReadResult::SdkError {
                    error_code: format!("{:?}", error.code()),
                    error: error.to_string(),
                },
            ),
            Err(error) => (
                false,
                ReadResult::LocalTimeout {
                    error: error.to_string(),
                },
            ),
        };
        Self {
            partition,
            ingress_slot,
            attempt,
            matches,
            result,
        }
    }

    pub(super) fn retryable(&self) -> bool {
        matches!(&self.result, ReadResult::SdkError { error_code, .. }
            if matches!(error_code.as_str(), "Unavailable" | "DeadlineExceeded"))
    }
}

pub(super) fn reads_passed(
    partition: u32,
    slots: [u8; 2],
    expected: &Bytes,
    reads: &[ReadObservation],
) -> bool {
    if slots[0] == slots[1]
        || reads
            .iter()
            .any(|read| read.partition != partition || !slots.contains(&read.ingress_slot))
    {
        return false;
    }
    let expected_sha256 = sha256_hex(expected);
    slots.into_iter().all(|slot| {
        let mut matched = false;
        for (index, read) in reads
            .iter()
            .filter(|read| read.ingress_slot == slot)
            .enumerate()
        {
            if read.attempt as usize != index + 1 {
                return false;
            }
            let matches = matches!(&read.result, ReadResult::Value {
                value_sha256, ttl_none: true,
            } if *value_sha256 == expected_sha256);
            if !matches && !read.retryable() {
                return false;
            }
            matched |= matches;
        }
        matched
    })
}

pub(super) async fn audit_reads<F>(
    partition: u32,
    slots: [u8; 2],
    expected: &Bytes,
    get: impl FnMut(u8) -> F,
) -> (bool, Vec<ReadObservation>)
where
    F: Future<Output = Result<Option<CacheValue>, ClientError>>,
{
    let mut reads = Vec::new();
    collect_reads(partition, slots, expected, get, |read| reads.push(read)).await;
    (reads_passed(partition, slots, expected, &reads), reads)
}

pub(super) async fn collect_reads<F>(
    partition: u32,
    slots: [u8; 2],
    expected: &Bytes,
    mut get: impl FnMut(u8) -> F,
    mut record: impl FnMut(ReadObservation),
) where
    F: Future<Output = Result<Option<CacheValue>, ClientError>>,
{
    for slot in slots {
        let deadline = Instant::now() + Duration::from_secs(8);
        for attempt in 1.. {
            let read = timeout_at(deadline, get(slot)).await;
            let observation = ReadObservation::new(partition, slot, attempt, expected, read);
            let retryable = observation.retryable();
            record(observation);
            if !retryable || Instant::now() >= deadline {
                break;
            }
            sleep_until((Instant::now() + Duration::from_millis(70)).min(deadline)).await;
            if Instant::now() >= deadline {
                break;
            }
        }
    }
}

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
        && owner.schema_version == 1
        && backup.schema_version == owner.schema_version
        && owner.prefix.partition == before.prefix.partition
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
    use hydracache_client_hc2::{ErrorCode, RetryAdvice};
    use std::time::SystemTime;

    const PARTITION: u32 = 78;
    const SLOTS: [u8; 2] = [1, 2];

    fn value(bytes: &'static [u8], expires_at: Option<SystemTime>) -> Option<CacheValue> {
        Some(CacheValue {
            value: Bytes::from_static(bytes),
            expires_at,
        })
    }

    fn reads_with_retry(first: Result<Option<CacheValue>, ClientError>) -> [ReadObservation; 3] {
        let expected = Bytes::from_static(b"expected");
        [
            ReadObservation::new(PARTITION, 1, 1, &expected, Ok(first)),
            ReadObservation::new(PARTITION, 1, 2, &expected, Ok(Ok(value(b"expected", None)))),
            ReadObservation::new(PARTITION, 2, 1, &expected, Ok(Ok(value(b"expected", None)))),
        ]
    }

    fn passes(reads: &[ReadObservation]) -> bool {
        reads_passed(PARTITION, SLOTS, &Bytes::from_static(b"expected"), reads)
    }

    #[test]
    fn plan027_wrong_successful_get_cannot_be_hidden_by_retry() {
        let reads = reads_with_retry(Ok(value(b"wrong", None)));
        assert!(!reads[0].retryable());
        assert!(!passes(&reads));
    }

    #[test]
    fn plan027_missing_successful_get_is_permanent_failure() {
        let reads = reads_with_retry(Ok(None));
        assert!(!reads[0].retryable());
        assert!(!passes(&reads));
    }

    #[test]
    fn plan027_unexpected_ttl_is_permanent_failure() {
        let reads = reads_with_retry(Ok(value(b"expected", Some(SystemTime::UNIX_EPOCH))));
        assert!(!reads[0].retryable());
        assert!(!passes(&reads));
    }

    #[test]
    fn plan027_transient_get_error_can_be_retried() {
        let reads = reads_with_retry(Err(ClientError::new(
            ErrorCode::Unavailable,
            RetryAdvice::SameConnection,
            "temporary",
        )));
        assert!(reads[0].retryable());
        assert!(passes(&reads));
        assert!(!passes(&reads[..2]));
        assert!(!passes(&reads[1..]));
    }

    #[tokio::test(start_paused = true)]
    async fn plan027_audit_continues_to_other_ingress_after_bad_get() {
        use std::{collections::VecDeque, future::ready};

        for (first, expected_pass) in [
            (Ok(value(b"wrong", None)), false),
            (Ok(None), false),
            (Ok(value(b"expected", Some(SystemTime::UNIX_EPOCH))), false),
            (
                Err(ClientError::new(
                    ErrorCode::Internal,
                    RetryAdvice::Never,
                    "bad response",
                )),
                false,
            ),
            (
                Err(ClientError::new(
                    ErrorCode::Unavailable,
                    RetryAdvice::SameConnection,
                    "temporary",
                )),
                true,
            ),
        ] {
            let mut replies = VecDeque::from([(1, first)]);
            if expected_pass {
                replies.push_back((1, Ok(value(b"expected", None))));
            }
            replies.push_back((2, Ok(value(b"expected", None))));
            let (passed, reads) =
                audit_reads(PARTITION, SLOTS, &Bytes::from_static(b"expected"), |slot| {
                    let (expected_slot, reply) = replies.pop_front().unwrap();
                    assert_eq!(slot, expected_slot);
                    ready(reply)
                })
                .await;
            assert!(replies.is_empty());
            assert_eq!(passed, expected_pass);
            assert_eq!(reads.len(), if expected_pass { 3 } else { 2 });
            assert_eq!(reads.last().unwrap().ingress_slot, 2);
        }
    }

    #[test]
    fn plan027_history_profile_requires_all_get_fields() {
        let cases = [
            (
                Ok(value(b"expected", None)),
                &["value_sha256", "ttl_none"][..],
            ),
            (Ok(None), &["missing"][..]),
            (
                Err(ClientError::new(
                    ErrorCode::Unavailable,
                    RetryAdvice::SameConnection,
                    "temporary",
                )),
                &["error_code", "error"][..],
            ),
        ];
        for (reply, result_fields) in cases {
            let [observation, ..] = reads_with_retry(reply);
            let record = serde_json::to_value(observation).unwrap();
            assert!(serde_json::from_value::<ReadObservation>(record.clone()).is_ok());
            for field in ["partition", "ingress_slot", "attempt", "matches", "result"] {
                let mut missing = record.clone();
                assert!(missing.as_object_mut().unwrap().remove(field).is_some());
                assert!(
                    serde_json::from_value::<ReadObservation>(missing).is_err(),
                    "{field}"
                );
            }
            for field in result_fields.iter().copied().chain(["outcome"]) {
                let mut missing = record.clone();
                assert!(missing["result"]
                    .as_object_mut()
                    .unwrap()
                    .remove(field)
                    .is_some());
                assert!(
                    serde_json::from_value::<ReadObservation>(missing).is_err(),
                    "{field}"
                );
            }
        }
    }

    #[tokio::test(start_paused = true)]
    async fn plan027_audit_never_reissues_get_at_the_deadline() {
        let mut calls = Vec::new();
        let (passed, reads) =
            audit_reads(PARTITION, SLOTS, &Bytes::from_static(b"expected"), |slot| {
                calls.push(slot);
                async move {
                    if slot == 1 {
                        tokio::time::sleep(Duration::from_millis(7_950)).await;
                        Err(ClientError::new(
                            ErrorCode::Unavailable,
                            RetryAdvice::SameConnection,
                            "temporary",
                        ))
                    } else {
                        Ok(value(b"expected", None))
                    }
                }
            })
            .await;
        assert_eq!(calls, SLOTS);
        assert_eq!(reads.len(), 2);
        assert!(!passed);
    }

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

    #[test]
    fn plan027_6e_proven_value_supersedes_provisional_value() {
        let [.., second] = reads_with_retry(Ok(value(b"expected", None)));
        let first = ReadObservation::new(
            PARTITION,
            1,
            1,
            &Bytes::from_static(b"last acknowledgement"),
            Ok(Ok(value(b"expected", None))),
        );
        assert!(passes(&[first, second]));
    }

    #[test]
    fn plan027_6e_active_copies_must_certify_the_registered_partition() {
        let before = image(1, true);
        let mut owner = image(1, true);
        let mut backup = image(2, false);
        for copy in [&mut owner, &mut backup] {
            copy.prefix.partition = PartitionId::new(PARTITION + 1);
            copy.prefix.version = 2;
        }
        assert!(!verified_image(
            [Some(&owner), Some(&backup)],
            &before,
            2,
            false
        ));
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
