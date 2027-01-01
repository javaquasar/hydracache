use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::io::{self, BufRead, BufReader};
use std::path::Path;

use serde_json::{json, Value};

use super::{verified_image, ReadObservation, ReadResult};
use crate::imap_m3::{history::Registration, read_index_trace::confirmation::Prefix};
use hydracache_server::IMapReplicaDigest;
use serde::{Deserialize, Serialize};

pub(in crate::imap_m3) const FILE: &str = "m3-reads.jsonl";

#[derive(Deserialize, Serialize)]
#[serde(tag = "event", rename_all = "snake_case", deny_unknown_fields)]
pub(in crate::imap_m3) enum Row {
    Before {
        partition: u32,
        slots: [u8; 2],
        checkpoint: Value,
    },
    Get {
        partition: u32,
        ingress_slot: u8,
        attempt: u32,
        result: ReadResult,
    },
    After {
        partition: u32,
        slots: [u8; 2],
        checkpoint: Value,
    },
    CutUnavailable {
        partition: u32,
        before: bool,
        error: String,
    },
}

impl From<ReadObservation> for Row {
    fn from(read: ReadObservation) -> Self {
        Self::Get {
            partition: read.partition,
            ingress_slot: read.ingress_slot,
            attempt: read.attempt,
            result: read.result,
        }
    }
}

fn rows(root: &Path) -> io::Result<impl Iterator<Item = io::Result<Row>>> {
    Ok(BufReader::new(File::open(root.join(FILE))?)
        .lines()
        .map(|line| Ok(serde_json::from_str(&line?)?)))
}

pub(in crate::imap_m3) fn terminal_cuts(root: &Path) -> io::Result<BTreeMap<u32, Value>> {
    let mut cuts = BTreeMap::new();
    for row in rows(root)? {
        if let Row::After {
            partition,
            checkpoint,
            ..
        } = row?
        {
            if cuts.insert(partition, checkpoint).is_some() {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "duplicate final M3 cut",
                ));
            }
        }
    }
    Ok(cuts)
}

struct CertifiedValue {
    prefix: Prefix,
    value: String,
}

type Versions = BTreeMap<u64, CertifiedValue>;

type WriterImages = BTreeMap<(u32, bool), Value>;

pub(in crate::imap_m3) fn image_observation(
    partition: u32,
    before: bool,
    checkpoint: &Value,
) -> Value {
    let owner = &checkpoint["digests"][0];
    json!({"partition":partition,"before":before,"prefix":owner["prefix"],"image_sha256":owner["image_sha256"]})
}

fn writer_images(
    timeline: &crate::imap_m3::bundle::Timeline,
    registration: &Registration,
) -> io::Result<WriterImages> {
    use crate::imap_m3::bundle::invalid;
    let active: BTreeSet<_> = registration
        .writer_attempts
        .iter()
        .enumerate()
        .filter(|(_, count)| count.is_some())
        .map(|(slot, _)| u32::deserialize(&registration.fixture["writers"][slot]["partition"]))
        .collect::<Result<_, _>>()?;
    let mut images = BTreeMap::new();
    for row in timeline.rows("writer_image") {
        let partition = u32::deserialize(&row["partition"])?;
        let before = bool::deserialize(&row["before"])?;
        if !active.contains(&partition) || images.insert((partition, before), row.clone()).is_some()
        {
            return Err(invalid("unexpected_writer_image"));
        }
    }
    Ok(images)
}

#[derive(Default, Debug, PartialEq, Eq, Serialize)]
pub(in crate::imap_m3) struct PutCounts {
    pub(in crate::imap_m3) attempts: usize,
    pub(in crate::imap_m3) acknowledged: usize,
    pub(in crate::imap_m3) refused: usize,
    pub(in crate::imap_m3) unknown: usize,
}

impl PutCounts {
    pub(in crate::imap_m3) fn lossless(&self) -> bool {
        self.attempts == self.acknowledged && self.refused == 0 && self.unknown == 0
    }
}

type WriterValues = BTreeMap<(u64, u64), (u32, u64, String)>;

pub(in crate::imap_m3) fn writer_values(
    root: &Path,
    registration: &Registration,
    history: &Value,
) -> io::Result<(WriterValues, PutCounts)> {
    let mut values = WriterValues::new();
    let mut counts = PutCounts::default();
    let definite_refusals: BTreeSet<(usize, u64)> = history
        .get("definite_refusals")
        .map(Deserialize::deserialize)
        .transpose()?
        .unwrap_or_default();
    let invalid = || io::Error::new(io::ErrorKind::InvalidData, "invalid M3 writer receipt");
    for (number, count) in registration.writer_attempts.iter().enumerate() {
        let Some(count) = count else { continue };
        let slot = number + 1;
        let file = File::open(root.join(format!("writer-{slot}.jsonl")))?;
        let mut seen = 0;
        for line in BufReader::new(file).lines() {
            let row: Value = serde_json::from_str(&line?)?;
            seen += 1;
            counts.attempts += 1;
            match row["outcome"].as_str() {
                Some("applied") => counts.acknowledged += 1,
                Some("rejected") => counts.refused += 1,
                Some("sdk_error") if definite_refusals.contains(&(slot, seen)) => {
                    counts.refused += 1
                }
                Some("sdk_error" | "local_timeout") => counts.unknown += 1,
                _ => return Err(invalid()),
            }
            if let Some(correlation) = row["correlation"].as_u64() {
                let generation = row["connection_generation"].as_u64().ok_or_else(invalid)?;
                let partition = u32::deserialize(&row["partition"])?;
                let value = row["value_sha256"].as_str().ok_or_else(invalid)?;
                if values
                    .insert(
                        (generation, correlation),
                        (partition, seen, value.to_owned()),
                    )
                    .is_some()
                {
                    return Err(invalid());
                }
            }
        }
        if seen != *count {
            return Err(invalid());
        }
    }
    Ok((values, counts))
}

fn certified_values(
    seed: &Value,
    proof: &Value,
    values: &WriterValues,
    origins: &BTreeMap<u64, &Value>,
    partitions: &BTreeMap<u32, Vec<&Value>>,
) -> Option<Versions> {
    let partition = u32::deserialize(&seed["partition"]).ok()?;
    let seed_prefix = super::super::history::checkpoint_prefix(&seed["checkpoint"], partition)?;
    let mut versions = BTreeMap::from([(
        seed_prefix.version,
        CertifiedValue {
            prefix: seed_prefix,
            value: seed["value_sha256"].as_str()?.to_owned(),
        },
    )]);
    let mut sequence = 0;
    for entry in partitions.get(&partition).into_iter().flatten() {
        let prefix: Prefix = serde_json::from_value(entry["proposal"].clone()).ok()?;
        if prefix == seed_prefix {
            continue;
        }
        let index = entry["index"].as_u64()?;
        let source = origins.get(&index)?;
        let id = source
            .get("own_proposal")
            .or_else(|| source["completed_by_successor"].get("original"))?;
        let (source_partition, seq, value) =
            values.get(&serde_json::from_value(id.clone()).ok()?)?;
        let prior = versions.last_key_value()?.1.prefix;
        if *source_partition != partition
            || *seq <= sequence
            || !super::super::read_index_trace::prefix_follows(prefix, Some(prior))
        {
            return None;
        }
        sequence = *seq;
        versions.insert(
            prefix.version,
            CertifiedValue {
                prefix,
                value: value.clone(),
            },
        );
    }
    let final_prefix: Prefix =
        serde_json::from_value(proof["terminal"][1][partition.to_string()].clone()).ok()?;
    (versions.last_key_value()?.1.prefix == final_prefix).then_some(versions)
}

#[derive(Default, Serialize)]
pub(in crate::imap_m3) struct Audit {
    pub(in crate::imap_m3) copies: bool,
    pub(in crate::imap_m3) gets: bool,
    pub(in crate::imap_m3) attempts: usize,
    pub(in crate::imap_m3) role_changes: usize,
    pub(in crate::imap_m3) reasons: Vec<Value>,
}

impl Audit {
    fn refuse(&mut self, partition: u32, line: usize, code: &str) {
        self.reasons
            .push(json!({"error":code,"partition":partition,"file":FILE,"line":line}));
    }
}

#[derive(Deserialize)]
struct Placement {
    member_slot: u8,
    epoch: u64,
    certified_version: u64,
    primary: bool,
    backup: bool,
}

fn cut(
    checkpoint: &Value,
    slots: [u8; 2],
    members: &[String; 3],
    seed: &IMapReplicaDigest,
    unchanged: bool,
) -> Option<IMapReplicaDigest> {
    let [owner, backup]: [IMapReplicaDigest; 2] =
        Deserialize::deserialize(&checkpoint["digests"]).ok()?;
    let placement: [Placement; 2] = Deserialize::deserialize(&checkpoint["placement"]).ok()?;
    if !verified_image(
        [Some(&owner), Some(&backup)],
        seed,
        owner.prefix.version,
        unchanged,
    ) || owner.topology_epoch < seed.topology_epoch
        || !placement
            .iter()
            .zip(slots)
            .zip([&owner, &backup])
            .enumerate()
            .all(|(index, ((placement, slot), digest))| {
                members
                    .get(usize::from(slot))
                    .is_some_and(|member| member == digest.member.node.as_str())
                    && digest.member.generation.value() == 1
                    && placement.member_slot == slot
                    && placement.epoch == digest.topology_epoch
                    && placement.certified_version == digest.prefix.version
                    && placement.primary == (index == 0)
                    && placement.backup == (index == 1)
            })
    {
        return None;
    }
    Some(owner)
}

struct Get {
    line: usize,
    slot: u8,
    attempt: u32,
    result: ReadResult,
}

type Cut = (usize, [u8; 2], Value);

#[derive(Default)]
struct PartitionAudit {
    before: Option<Cut>,
    after: Option<Cut>,
    reads: Vec<Get>,
}

impl PartitionAudit {
    fn check_reads(
        &self,
        partition: u32,
        slots: [u8; 2],
        allowed: &BTreeSet<&str>,
        audit: &mut Audit,
    ) {
        let mut last_attempt = [0u32; 2];
        let mut matched = [false; 2];
        for get in &self.reads {
            let Some(number) = slots.iter().position(|&slot| slot == get.slot) else {
                audit.refuse(partition, get.line, "unexpected_get_ingress");
                continue;
            };
            let next = last_attempt[number].checked_add(1);
            if Some(get.attempt) != next || matched[number] {
                audit.refuse(partition, get.line, "invalid_get_attempt_sequence");
            }
            last_attempt[number] = get.attempt;
            let failure = match &get.result {
                ReadResult::Value {
                    ttl_none: false, ..
                } => Some("unexpected_get_ttl"),
                ReadResult::Value { value_sha256, .. } => {
                    matched[number] = true;
                    if allowed.is_empty()
                        || (allowed.contains(value_sha256.as_str()) && allowed.len() > 1)
                    {
                        Some("history_incomplete")
                    } else if allowed.contains(value_sha256.as_str()) {
                        None
                    } else {
                        Some("unexpected_get_value")
                    }
                }
                ReadResult::Missing { .. } => Some("missing_get_value"),
                ReadResult::SdkError { error_code, .. }
                    if matches!(error_code.as_str(), "Unavailable" | "DeadlineExceeded") =>
                {
                    None
                }
                _ => Some("get_failed"),
            };
            if let Some(failure) = failure {
                audit.refuse(partition, get.line, failure);
            }
        }
        if matched != [true, true] {
            audit.refuse(partition, 0, "missing_successful_get");
        }
    }
}

pub(in crate::imap_m3) fn verify(
    root: &Path,
    registration: &Registration,
    history: &Value,
    values: &WriterValues,
    timeline: &crate::imap_m3::bundle::Timeline,
) -> io::Result<Audit> {
    verify_rows(
        rows(root)?,
        registration,
        history,
        values,
        &writer_images(timeline, registration)?,
    )
}

fn verify_rows(
    rows: impl IntoIterator<Item = io::Result<Row>>,
    registration: &Registration,
    history: &Value,
    values: &WriterValues,
    images: &WriterImages,
) -> io::Result<Audit> {
    let mut audit = Audit {
        copies: true,
        gets: true,
        ..Audit::default()
    };
    let mut partitions = BTreeMap::<u32, PartitionAudit>::new();
    for (number, row) in rows.into_iter().enumerate() {
        let line = number + 1;
        match row? {
            Row::Before {
                partition,
                slots,
                checkpoint,
            } => {
                let item = partitions.entry(partition).or_default();
                if item.before.replace((line, slots, checkpoint)).is_some()
                    || !item.reads.is_empty()
                    || item.after.is_some()
                {
                    audit.copies = false;
                    audit.refuse(partition, line, "invalid_before_cut_order");
                }
            }
            Row::After {
                partition,
                slots,
                checkpoint,
            } => {
                let item = partitions.entry(partition).or_default();
                if item.after.replace((line, slots, checkpoint)).is_some() || item.before.is_none()
                {
                    audit.copies = false;
                    audit.refuse(partition, line, "invalid_after_cut_order");
                }
            }
            Row::Get {
                partition,
                ingress_slot,
                attempt,
                result,
            } => {
                audit.attempts += 1;
                let item = partitions.entry(partition).or_default();
                if item.before.is_none() || item.after.is_some() {
                    audit.gets = false;
                    audit.refuse(partition, line, "get_outside_certified_cuts");
                }
                item.reads.push(Get {
                    line,
                    slot: ingress_slot,
                    attempt,
                    result,
                });
            }
            Row::CutUnavailable { partition, .. } => {
                audit.copies = false;
                audit.refuse(partition, line, "history_incomplete");
            }
        }
    }
    let fixture = &registration.fixture;
    let seeds = [&fixture["copy"], &fixture["ranking"]]
        .into_iter()
        .chain(fixture["writers"].as_array().into_iter().flatten());
    let origins: BTreeMap<_, _> = history["put_effect_origins"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|row| Some((row["index"].as_u64()?, &row["origin"])))
        .collect();
    let mut effects = BTreeMap::<_, Vec<_>>::new();
    for row in history["prefix_entries"].as_array().into_iter().flatten() {
        if row["result"] == "effective" {
            effects
                .entry(u32::deserialize(&row["proposal"]["partition"])?)
                .or_default()
                .push(row);
        }
    }
    for seed in seeds {
        let partition = u32::deserialize(&seed["partition"])?;
        let Some(item) = partitions.remove(&partition) else {
            audit.copies = false;
            audit.gets = false;
            audit.refuse(partition, 0, "missing_read_audit");
            continue;
        };
        let initial: [u8; 2] = Deserialize::deserialize(&seed["slots"])?;
        let digest: IMapReplicaDigest =
            Deserialize::deserialize(&seed["checkpoint"]["digests"][0])?;
        if cut(
            &seed["checkpoint"],
            initial,
            &registration.members,
            &digest,
            true,
        )
        .is_none()
        {
            audit.copies = false;
            audit.refuse(partition, 0, "seed_copy_mismatch");
        }
        let unchanged = seed["writer_slot"].as_u64().is_none_or(|slot| {
            registration
                .writer_attempts
                .get(slot.saturating_sub(1) as usize)
                .is_none_or(Option::is_none)
        });
        let copied = initial.contains(&0);
        let mut checked = |cut_row: &Cut, before: bool| {
            if !unchanged
                && images.get(&(partition, before))
                    != Some(&image_observation(partition, before, &cut_row.2))
            {
                audit.refuse(partition, cut_row.0, "writer_image_digest_mismatch");
                return None;
            }
            matches!(cut_row.1, [1, 2] | [2, 1])
                .then(|| {
                    cut(
                        &cut_row.2,
                        cut_row.1,
                        &registration.members,
                        &digest,
                        unchanged,
                    )
                })
                .flatten()
                .filter(|cut| !copied || cut.topology_epoch > digest.topology_epoch)
        };
        let versions = certified_values(seed, history, values, &origins, &effects);
        let mut allowed = BTreeSet::new();
        if let Some(((before, after), versions)) = item
            .before
            .as_ref()
            .and_then(|row| checked(row, true))
            .zip(item.after.as_ref().and_then(|row| checked(row, false)))
            .zip(versions.as_ref())
        {
            let lower = before.prefix.version;
            let upper = after.prefix.version;
            if lower <= upper
                && before.topology_epoch <= after.topology_epoch
                && versions
                    .get(&lower)
                    .is_some_and(|row| row.prefix == before.prefix.into())
                && versions
                    .last_key_value()
                    .is_some_and(|(_, row)| row.prefix == after.prefix.into())
                && (lower != upper || before.image_sha256 == after.image_sha256)
                && (before.member == after.member || before.topology_epoch < after.topology_epoch)
            {
                allowed.extend(
                    versions
                        .range(lower..=upper)
                        .map(|(_, row)| row.value.as_str()),
                );
            }
        }
        if allowed.is_empty() {
            audit.copies = false;
            audit.refuse(
                partition,
                item.after.as_ref().map_or(0, |row| row.0),
                "history_incomplete",
            );
        }
        if item.after.as_ref().is_some_and(|row| row.1 != initial) {
            audit.role_changes += 1;
        }
        let reasons_before_reads = audit.reasons.len();
        if let Some(before) = &item.before {
            item.check_reads(partition, before.1, &allowed, &mut audit);
        } else {
            audit.refuse(partition, 0, "missing_get_before_cut");
        }
        audit.gets &= audit.reasons.len() == reasons_before_reads;
    }
    if !partitions.is_empty() {
        audit.copies = false;
        audit.gets = false;
        for partition in partitions.keys() {
            audit.refuse(*partition, 0, "unregistered_read_partition");
        }
    }
    Ok(audit)
}

#[cfg(test)]
mod tests {
    use super::super::super::history::HistoryProfile;
    use super::*;

    const PARTITION: u32 = 30;
    const SLOTS: [u8; 2] = [1, 2];

    fn digest(value: &str) -> String {
        super::super::sha256_hex(value.as_bytes())
    }

    fn prefix(partition: u32, version: u8) -> Prefix {
        Prefix {
            partition,
            version: u64::from(version),
            epoch: 5,
            previous: [version - 1; 32],
            digest: [version; 32],
        }
    }

    fn checkpoint(prefix: Prefix, slots: [u8; 2], epoch: u64) -> Value {
        let digests = std::array::from_fn::<_, 2, _>(|index| {
            json!({
                "schema_version":1, "member":{"node":format!("member-{}", slots[index]),"generation":1},
                "topology_epoch":epoch,"primary":index == 0,"prefix":prefix,
                "image_sha256":([prefix.version as u8; 32]),"rows":1,"retained_outcomes":1
            })
        });
        let placement = std::array::from_fn::<_, 2, _>(|index| {
            json!({
                "member_slot":slots[index],"epoch":epoch,"certified_version":prefix.version,
                "primary":index == 0,"backup":index == 1
            })
        });
        json!({"placement":placement,"digests":digests})
    }

    fn seed(partition: u32, slots: [u8; 2]) -> Value {
        json!({"partition":partition,"slots":slots,"value_sha256":digest("seed"),
            "checkpoint":checkpoint(prefix(partition, 1), slots, 5)})
    }

    fn proof(sequence: &[u64], registered_attempts: u64) -> (Registration, Value, WriterValues) {
        let mut writer = seed(PARTITION, SLOTS);
        writer["writer_slot"] = json!(1);
        let mut idle = seed(40, [2, 1]);
        idle["writer_slot"] = json!(2);
        let registration = Registration {
            profile: HistoryProfile::V2,
            members: [0, 1, 2].map(|slot| format!("member-{slot}")),
            run: "example".into(),
            forward: false,
            partitions: vec![],
            writer_attempts: [Some(registered_attempts), None],
            fixture: json!({"copy":seed(10,[0,1]),"ranking":seed(20,SLOTS),"writers":[writer,idle]}),
        };
        let mut entries = Vec::new();
        let mut origins = Vec::new();
        for (number, &seq) in sequence.iter().enumerate() {
            let version = number + 2;
            entries.push(json!({"index":version + 10,"proposal":prefix(PARTITION, version as u8),"result":"effective"}));
            let origin = if seq == 2 && registered_attempts == 3 {
                json!({"completed_by_successor":{"original":[75101,seq],"successor":[75101,3]}})
            } else {
                json!({"own_proposal":[75101,seq]})
            };
            origins.push(json!({"index":version + 10, "origin":origin}));
        }
        let terminal = [10, 20, 30, 40]
            .into_iter()
            .map(|partition| {
                let version = if partition == PARTITION {
                    sequence.len() + 1
                } else {
                    1
                };
                (partition, prefix(partition, version as u8))
            })
            .collect::<BTreeMap<_, _>>();
        let history = json!({"prefix_entries":entries,"put_effect_origins":origins,"terminal":[null,terminal,terminal]});
        let values = (1..=registered_attempts)
            .zip(["a", "b", "c"])
            .map(|(seq, value)| ((75101, seq), (PARTITION, seq, digest(value))))
            .collect();
        (registration, history, values)
    }

    fn get(partition: u32, ingress_slot: u8, value: &str) -> Row {
        Row::Get {
            partition,
            ingress_slot,
            attempt: 1,
            result: ReadResult::Value {
                value_sha256: digest(value),
                ttl_none: true,
            },
        }
    }

    fn read_rows(lower: u8, upper: u8, value: &str) -> Vec<Row> {
        [10, 20, 30, 40]
            .into_iter()
            .flat_map(|partition| {
                let (lower, upper, value, slots) = if partition == PARTITION {
                    (lower, upper, value, SLOTS)
                } else {
                    (1, 1, "seed", if partition == 40 { [2, 1] } else { SLOTS })
                };
                [
                    Row::Before {
                        partition,
                        slots,
                        checkpoint: checkpoint(prefix(partition, lower), slots, 6),
                    },
                    get(partition, slots[0], value),
                    get(partition, slots[1], value),
                    Row::After {
                        partition,
                        slots,
                        checkpoint: checkpoint(prefix(partition, upper), slots, 6),
                    },
                ]
            })
            .collect()
    }

    fn audit(sequence: &[u64], attempts: u64, rows: Vec<Row>) -> Audit {
        let (registration, history, values) = proof(sequence, attempts);
        let images = rows
            .iter()
            .filter_map(|row| match row {
                Row::Before {
                    partition: PARTITION,
                    slots,
                    checkpoint: saved,
                }
                | Row::After {
                    partition: PARTITION,
                    slots,
                    checkpoint: saved,
                } => {
                    let before = matches!(row, Row::Before { .. });
                    let prefix =
                        serde_json::from_value(saved["digests"][0]["prefix"].clone()).ok()?;
                    Some((
                        (PARTITION, before),
                        image_observation(PARTITION, before, &checkpoint(prefix, *slots, 5)),
                    ))
                }
                _ => None,
            })
            .collect();
        verify_rows(
            rows.into_iter().map(Ok),
            &registration,
            &history,
            &values,
            &images,
        )
        .unwrap()
    }

    #[test]
    fn plan027_6e_ack_unknown_ack_table() {
        let counts = PutCounts {
            attempts: 3,
            acknowledged: 2,
            unknown: 1,
            refused: 0,
        };
        let cases: &[(&[u64], u8, &str, bool)] = &[
            (&[1, 3], 3, "c", true),
            (&[1, 2, 3], 4, "c", true),
            (&[1, 2, 3], 4, "b", false),
            (&[1, 3, 2], 4, "b", false),
            (&[1, 2, 2, 3], 5, "c", false),
        ];
        for &(effects, version, get_value, preserved) in cases {
            let report = audit(effects, 3, read_rows(version, version, get_value));
            assert_eq!(
                report.copies && report.gets,
                preserved,
                "{effects:?}: {:?}",
                report.reasons
            );
            assert!(!(report.copies && report.gets && counts.lossless()));
        }
        assert!(!PutCounts {
            attempts: 1,
            refused: 1,
            ..PutCounts::default()
        }
        .lossless());
    }

    #[test]
    fn plan027_6e_validates_effect_of_unknown_after_last_ack() {
        let report = audit(&[1, 2], 2, read_rows(3, 3, "b"));
        assert!(report.copies && report.gets, "{:?}", report.reasons);
        let stale_ack = audit(&[1, 2], 2, read_rows(3, 3, "a"));
        assert!(stale_ack.copies && !stale_ack.gets);
        assert!(stale_ack
            .reasons
            .iter()
            .any(|row| row["error"] == "unexpected_get_value"));
    }

    #[test]
    fn plan027_6e_each_get_and_both_certificate_copies_are_required() {
        for failure in [
            "value",
            "missing",
            "ttl",
            "ingress",
            "certificate",
            "both_images",
            "missing_cut",
        ] {
            let mut rows = read_rows(2, 2, "a");
            match failure {
                "value" => {
                    let mut right = get(PARTITION, 1, "a");
                    if let Row::Get { attempt, .. } = &mut right {
                        *attempt = 2;
                    }
                    rows[9] = get(PARTITION, 1, "wrong");
                    rows.insert(10, right);
                }
                "missing" => {
                    let Row::Get { result, .. } = &mut rows[9] else {
                        unreachable!()
                    };
                    *result = ReadResult::Missing { missing: true };
                }
                "ttl" => {
                    let Row::Get {
                        result: ReadResult::Value { ttl_none, .. },
                        ..
                    } = &mut rows[9]
                    else {
                        unreachable!()
                    };
                    *ttl_none = false;
                }
                "ingress" => {
                    rows.remove(10);
                }
                "missing_cut" => {
                    rows.remove(11);
                }
                "certificate" => {
                    let Row::After { checkpoint, .. } = &mut rows[11] else {
                        unreachable!()
                    };
                    checkpoint["digests"][1]["prefix"]["previous"][0] = json!(17);
                }
                "both_images" => {
                    for row in &mut rows[8..=11] {
                        if let Row::Before { checkpoint, .. } | Row::After { checkpoint, .. } = row
                        {
                            for slot in 0..2 {
                                checkpoint["digests"][slot]["image_sha256"] = json!(([77; 32]));
                            }
                        }
                    }
                }
                _ => unreachable!(),
            }
            let report = audit(&[1], 1, rows);
            assert!(!report.copies || !report.gets, "{failure}");
            let reason = match failure {
                "value" => "unexpected_get_value",
                "missing" => "missing_get_value",
                "ttl" => "unexpected_get_ttl",
                "ingress" => "missing_successful_get",
                "both_images" => "writer_image_digest_mismatch",
                _ => "history_incomplete",
            };
            assert!(
                report.reasons.iter().any(|row| row["error"] == reason),
                "{failure}: {:?}",
                report.reasons
            );
        }
    }

    #[test]
    fn plan027_6e_moving_cut_requires_provable_get_bounds() {
        let report = audit(&[1, 2], 2, read_rows(2, 3, "a"));
        assert!(report.copies && !report.gets);
        assert!(report
            .reasons
            .iter()
            .any(|row| row["error"] == "history_incomplete"));
        let wrong = audit(&[1, 2], 2, read_rows(2, 3, "foreign"));
        assert!(wrong
            .reasons
            .iter()
            .any(|row| row["error"] == "unexpected_get_value"));
    }
}
