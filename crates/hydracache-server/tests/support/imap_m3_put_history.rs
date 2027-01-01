use std::collections::{BTreeMap, BTreeSet};
use std::io::{BufRead, BufReader};
use std::path::Path;

use hydracache::{
    ClusterEpoch, ClusterGeneration, ClusterNodeId, PartitionId, PartitionReplicaIdentity,
    ReplicatedValueRecord,
};
use hydracache_client_protocol::{ClientRequest, ClientResponse, Namespace, StructuredKey};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

use super::{
    confirmation::{Prefix, Role, Roles},
    history::Registration,
    physical_redeliveries, prefix_follows, redelivery_hashes, validate_traced_attempt, Event,
    Invocation, InvocationRows, Outcome, OwnerRecords, PutPath, ServerRow, Value, WriterAttempt,
    CLEAN_BACKUPS,
};
use crate::{fixture_imap_scope, hex_digest, sha256_hex};

struct Call {
    id: Invocation,
    applied: bool,
    installed: Vec<(Prefix, Option<Prefix>)>,
    submitted: Vec<Prefix>,
    invalidated: Vec<Prefix>,
    predecessor: Option<(Prefix, Option<Prefix>)>,
}

fn image_matches(image: &Value, expected: &Value) -> Result<(), &'static str> {
    if image["key_sha256"] != expected["key_sha256"] {
        return Err("history_installed_key_digest_mismatch");
    }
    if image["value_sha256"] != expected["value_sha256"] {
        return Err("history_installed_value_digest_mismatch");
    }
    for field in ["partition", "version", "previous", "epoch"] {
        if image["prefix"][field] != expected["prefix"][field] {
            return Err("history_install_position_mismatch");
        }
    }
    if image["prefix"]["digest"] != expected["prefix"]["digest"] {
        return Err("history_install_certificate_mismatch");
    }
    Ok(())
}

fn inspect_images(path: &Value, expected: &[Value]) -> Result<(), &'static str> {
    let watch = &path["continuity"];
    let installations = array(&watch["installations"]);
    if installations.len() != expected.len() {
        return Err("history_install_image_missing");
    }
    let events = array(&path["events"]);
    let count = |stage, outcome| {
        events
            .iter()
            .filter(|row| row["stage"] == stage && row["outcome"] == outcome)
            .count()
    };
    if installations
        .iter()
        .filter(|row| row["kind"] == "write")
        .count()
        != count("local_install", "pending")
    {
        return Err("history_install_image_missing");
    }
    for (index, (row, image)) in installations.iter().zip(expected).enumerate() {
        if row["number"] != index + 1 {
            return Err("history_install_number_mismatch");
        }
        image_matches(&row["image"], image)?;
        let flush = match row["kind"].as_str() {
            Some("write") if count("local_flush", "durable") == 1 => "durable",
            Some("write") if count("local_flush", "failed") == 1 => "failed",
            Some("write") => "not_started",
            Some("predecessor") if watch["predecessor"].is_object() => "durable",
            Some("predecessor") if count("prepare", "predecessor_failed") > 0 => {
                if !matches!(row["flush"].as_str(), Some("failed" | "durable")) {
                    return Err("history_install_flush_mismatch");
                }
                continue;
            }
            Some("continuation") => {
                let attempt = row["attempt"]
                    .as_u64()
                    .ok_or("history_invalid_install_attempt")?;
                let continuation = array(&path["continuations"])
                    .iter()
                    .find(|cut| cut["attempt"] == attempt)
                    .ok_or("history_invalid_install_attempt")?;
                if continuation["prepared"]["prefix"] != image["prefix"] {
                    return Err("history_continuation_install_mismatch");
                }
                if continuation["durable"] == true {
                    "durable"
                } else {
                    "failed"
                }
            }
            _ => return Err("history_invalid_install_attempt"),
        };
        if row["flush"] != flush {
            return Err("history_install_flush_mismatch");
        }
    }
    let durable = installations.iter().filter(|row| row["flush"] == "durable");
    let effective_images = || durable.clone().map(|row| &row["image"]);
    let mutation = watch.get("mutation").filter(|row| !row.is_null());
    let proposed = array(&watch["proposed_images"]);
    for image in mutation.into_iter().chain(proposed) {
        let installed = effective_images()
            .find(|row| row["prefix"] == image["prefix"])
            .ok_or("history_uninstalled_proposal_image")?;
        image_matches(image, installed)?;
    }
    // A watched submission updates mutation and appends the same image in
    // proposal order. A later installation can stop before it is proposed.
    if let Some(last) = proposed.last() {
        let mutation = mutation.ok_or("history_mutation_image_missing")?;
        if mutation != last {
            return Err("history_mutation_image_mismatch");
        }
    }
    if !watch["fresh_install"].is_null()
        && !expected
            .iter()
            .any(|image| image["prefix"] == watch["fresh_install"]["prefix"])
    {
        return Err("history_fresh_install_mismatch");
    }
    let registration = &watch["registration"];
    if registration.is_object()
        && (registration["owner"]["generation"] != 1
            || array(&registration["backups"])
                .iter()
                .any(|role| role["generation"] != 1))
    {
        return Err("history_registration_roles_mismatch");
    }
    Ok(())
}

fn array(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

pub(super) type Transition = (Prefix, Option<Prefix>);

#[derive(serde::Serialize)]
#[serde(rename_all = "snake_case")]
enum EffectOrigin {
    OwnProposal(Invocation),
    CompletedBySuccessor {
        original: Invocation,
        successor: Invocation,
    },
}

fn assign_effects(
    calls: &[Call],
    effective: &[Transition],
) -> Result<Vec<EffectOrigin>, &'static str> {
    let mut originals = BTreeMap::new();
    for call in calls {
        for &transition in &call.installed {
            let first = originals
                .entry(transition.0.digest)
                .or_insert((call, transition));
            if first.0.id != call.id || first.1 != transition {
                return Err("history_effect_multiple_originals");
            }
        }
    }
    let mut successors = BTreeMap::new();
    for call in calls {
        if let Some(transition) = call.predecessor {
            let (original, _) = originals
                .get(&transition.0.digest)
                .filter(|(original, expected)| original.id != call.id && *expected == transition)
                .ok_or("history_predecessor_without_original")?;
            if original.applied {
                return Err("history_predecessor_already_acknowledged");
            }
            successors.entry(transition.0.digest).or_insert(call.id);
        }
    }
    let mut origins = Vec::new();
    let mut credited = BTreeSet::new();
    for &(prefix, prior) in effective {
        let (original, _) = originals
            .get(&prefix.digest)
            .filter(|(_, expected)| *expected == (prefix, prior))
            .ok_or("history_effect_without_original")?;
        if !credited.insert(original.id) {
            return Err("history_call_multiple_effects");
        }
        let origin = if original.submitted.contains(&prefix) {
            EffectOrigin::OwnProposal(original.id)
        } else if let Some(&successor) = successors.get(&prefix.digest) {
            EffectOrigin::CompletedBySuccessor {
                original: original.id,
                successor,
            }
        } else {
            return Err("history_effect_without_submission");
        };
        origins.push(origin);
    }
    let effective: BTreeSet<_> = effective.iter().map(|(prefix, _)| prefix.digest).collect();
    for call in calls {
        for (index, &(prefix, _)) in call.installed.iter().enumerate() {
            if call.invalidated.contains(&prefix) && effective.contains(&prefix.digest) {
                return Err("history_invalidated_proposal_has_effect");
            }
            if index + 1 < call.installed.len()
                && call.submitted.contains(&prefix)
                && !call.invalidated.contains(&prefix)
            {
                return Err("history_missing_proposal_invalidation");
            }
        }
        if call.applied && !credited.contains(&call.id) {
            return Err("history_success_without_effect");
        }
    }
    Ok(origins)
}

struct Key {
    raw: Vec<u8>,
    storage: String,
    partition: PartitionId,
}

impl Key {
    fn read(
        seed: &Value,
        profile: super::history::HistoryProfile,
        kind: &str,
    ) -> Result<Self, &'static str> {
        let invalid = "history_invalid_fixture_key";
        let raw: Vec<u8> = match profile {
            super::history::HistoryProfile::V1 => {
                Vec::deserialize(&seed["key_bytes"]).map_err(|_| invalid)?
            }
            super::history::HistoryProfile::V2 => {
                let index = seed["key_fixture_index"]
                    .as_u64()
                    .filter(|index| *index < 5000)
                    .ok_or(invalid)?;
                format!("m3/{kind}/{index}").into_bytes()
            }
        };
        let (partition, storage) = fixture_imap_scope()
            .locate(raw.clone())
            .map_err(|_| invalid)?;
        if seed["partition"] != partition.value()
            || seed["key_sha256"] != sha256_hex(&raw)
            || seed["storage_key_sha256"] != sha256_hex(storage.as_bytes())
        {
            return Err(invalid);
        }
        Ok(Self {
            raw,
            storage,
            partition,
        })
    }
}

struct Writer<'a> {
    slot: u8,
    key: Key,
    owner: &'a str,
    backups: Vec<&'a str>,
    roles: Roles,
}

impl Writer<'_> {
    fn check_roles(&self, path: &PutPath) -> Result<(), &'static str> {
        let cuts = path
            .replication
            .iter()
            .map(|cut| &cut.roles)
            .chain(path.continuations.iter().map(|cut| &cut.roles))
            .chain(
                path.continuations
                    .iter()
                    .filter_map(|cut| cut.prepared.as_ref())
                    .map(|cut| &cut.roles),
            )
            .chain(path.confirmations.iter().map(|cut| &cut.original_roles));
        if cuts.into_iter().any(|roles| *roles != self.roles)
            || path
                .replica_acks
                .iter()
                .any(|ack| !self.roles.backups.contains(&ack.replica))
            || path
                .replica_applies
                .iter()
                .any(|apply| self.roles.backups.get(apply.slot) != Some(&apply.expected.replica))
        {
            return Err("history_writer_roles_mismatch");
        }
        for registration in path
            .continuity
            .iter()
            .map(|watch| &watch["registration"])
            .chain(path.initial_registration.iter())
            .filter(|registration| !registration.is_null())
        {
            let member_matches = |row: &Value, name: &str, role: Role| {
                row["node_sha256"] == sha256_hex(name.as_bytes())
                    && row["generation"] == role.generation
                    && row.get("node").is_none_or(|node| *node == role.node)
            };
            let backups = array(&registration["backups"]);
            if registration["partition"] != self.key.partition.value()
                || !member_matches(&registration["owner"], self.owner, self.roles.owner)
                || backups.len() != self.backups.len()
                || backups
                    .iter()
                    .zip(self.backups.iter().zip(&self.roles.backups))
                    .any(|(row, (&name, &role))| !member_matches(row, name, role))
            {
                return Err("history_registration_roles_mismatch");
            }
        }
        Ok(())
    }

    fn value(&self, seq: u64) -> String {
        format!("m3-writer-{}-{seq}", self.slot)
    }

    fn request(&self, value: &str) -> ClientRequest {
        ClientRequest::Put {
            ns: Namespace::new("hc2").unwrap(),
            key: StructuredKey::new(vec![hex_digest(&self.key.raw)]).unwrap(),
            value: value.as_bytes().to_vec(),
            ttl_ms: None,
            dimensions: Vec::new(),
        }
    }

    fn image(&self, request: &ClientRequest, epoch: u64, prior: Option<Prefix>) -> Value {
        // The anonymous, no-TTL PUT is hashed as the journal's Mutation, with
        // identity serialized as null and the default optional fields omitted.
        // Field order is part of the serialized input to Mutation::certificate.
        #[derive(Serialize)]
        struct Mutation<'a> {
            owner: PartitionReplicaIdentity,
            backups: Vec<PartitionReplicaIdentity>,
            previous: [u8; 32],
            key: &'a str,
            identity: Option<String>,
            record: ReplicatedValueRecord,
            decision: Decision,
        }
        #[derive(Serialize)]
        struct Decision {
            request: [u8; 32],
            response: ClientResponse,
        }
        let sha256 = |bytes: &[u8]| -> [u8; 32] { Sha256::digest(bytes).into() };
        let ClientRequest::Put { value, .. } = request else {
            unreachable!("M3 writes only PUTs");
        };
        let member = |node: &str| PartitionReplicaIdentity {
            node: ClusterNodeId::new(node),
            generation: ClusterGeneration::new(1),
        };
        let version = prior.map_or(1, |prior| prior.version + 1);
        let previous = prior.map_or([0; 32], |prior| prior.digest);
        let mutation = Mutation {
            owner: member(self.owner),
            backups: self.backups.iter().map(|name| member(name)).collect(),
            previous,
            key: &self.key.storage,
            identity: None,
            record: ReplicatedValueRecord::value(
                self.key.partition,
                version,
                ClusterEpoch::new(epoch),
                value.clone(),
            ),
            decision: Decision {
                request: sha256(&serde_json::to_vec(request).unwrap()),
                response: ClientResponse::Stored,
            },
        };
        let prefix = Prefix {
            partition: self.key.partition.value(),
            epoch,
            version,
            previous,
            digest: sha256(&serde_json::to_vec(&mutation).unwrap()),
        };
        json!({"prefix":prefix,"key_sha256":sha256(self.key.storage.as_bytes()),
            "value_sha256":sha256(value)})
    }
}

struct Ledger<'a> {
    originals: BTreeMap<[u8; 32], (Transition, Value)>,
    certified: BTreeMap<[u8; 32], CertifiedEffect>,
    epochs: BTreeMap<(u8, u64), &'a Value>,
}

struct CertifiedEffect {
    prefix: Prefix,
    index: u64,
    member_lines: [Option<usize>; 3],
}

impl<'a> Ledger<'a> {
    fn new(epochs: &'a [ServerRow<Value>]) -> Self {
        Self {
            originals: BTreeMap::new(),
            certified: BTreeMap::new(),
            epochs: epochs
                .iter()
                .filter(|row| row.record["event"] == "apply")
                .filter_map(|row| {
                    Some((
                        (row.member_slot, row.record["index"].as_u64()?),
                        &row.record,
                    ))
                })
                .collect(),
        }
    }

    fn read_effects(&mut self, report: &Value) -> Result<Vec<(u64, Transition)>, Value> {
        let mut effects = Vec::new();
        for entry in array(&report["prefix_entries"]) {
            let invalid = |reason| json!({"error":reason,"index":entry["index"]});
            let proposal = Prefix::deserialize(&entry["proposal"])
                .map_err(|_| invalid("history_invalid_raft_prefix"))?;
            let hash = <[u8; 32]>::deserialize(&entry["entry_sha256"])
                .map_err(|_| invalid("history_invalid_raft_entry_hash"))?;
            if hex_digest(&hash) != redelivery_hashes(proposal).1 {
                return Err(invalid("history_raft_entry_hash_mismatch"));
            }
            if entry["before"] != entry["after"] && entry["after"] == entry["proposal"] {
                let index = entry["index"]
                    .as_u64()
                    .ok_or_else(|| invalid("history_invalid_raft_prefix"))?;
                let prior = Option::<Prefix>::deserialize(&entry["before"])
                    .map_err(|_| invalid("history_invalid_raft_prefix"))?;
                let mut member_lines = [None; 3];
                for member in array(&entry["members"]) {
                    let slot = usize::deserialize(&member["member_slot"])
                        .ok()
                        .filter(|&slot| slot < member_lines.len())
                        .ok_or_else(|| invalid("history_invalid_raft_effect_origin"))?;
                    member_lines[slot] = Some(
                        usize::deserialize(&member["effect_line"])
                            .map_err(|_| invalid("history_invalid_raft_effect_origin"))?,
                    );
                }
                self.certified.insert(
                    proposal.digest,
                    CertifiedEffect {
                        prefix: proposal,
                        index,
                        member_lines,
                    },
                );
                if prior.is_some() {
                    effects.push((index, (proposal, prior)));
                }
            }
        }
        Ok(effects)
    }
}

fn transition(row: &Value, prefix: &Value) -> Result<Transition, &'static str> {
    let invalid = "history_install_position_mismatch";
    let prior = row.get("prior").ok_or(invalid)?;
    let position = (
        Prefix::deserialize(prefix).map_err(|_| invalid)?,
        Option::<Prefix>::deserialize(prior).map_err(|_| invalid)?,
    );
    if !prefix_follows(position.0, position.1) {
        return Err(invalid);
    }
    Ok(position)
}

fn completed_read(invocation: &InvocationRows, context: &str) -> Option<u64> {
    invocation.owner.iter().find_map(|row| match &row.event {
        Event::Finished {
            context: Some(observed),
            index,
            outcome: Outcome::Completed,
            ..
        } if observed == context => *index,
        _ => None,
    })
}

pub(super) struct PredecessorWitness<'a> {
    pub(super) position: Transition,
    pub(super) lower: u64,
    pub(super) sent: bool,
    pub(super) outcome: &'a str,
    roles: Roles,
}

pub(super) fn predecessor_witness<'a>(
    path: &'a PutPath,
    invocation: &InvocationRows,
) -> Result<Option<PredecessorWitness<'a>>, &'static str> {
    let watch = path.continuity.as_ref().unwrap_or(&Value::Null);
    let completion = &watch["predecessor"];
    if completion.is_null() {
        return Ok(None);
    }
    let invalid = "history_predecessor_completion_mismatch";
    let position = transition(completion, &completion["prefix"]).map_err(|_| invalid)?;
    let prefix = position.0;
    let context = completion["proof_context"].as_str().ok_or(invalid)?;
    let lower =
        completed_read(invocation, context).ok_or("history_predecessor_initial_proof_missing")?;
    let roles = Roles::deserialize(&completion["roles"]).map_err(|_| invalid)?;
    let owner = invocation
        .owner
        .iter()
        .find_map(|row| match &row.event {
            Event::Issued {
                context: observed,
                authority,
                ..
            } if observed == context => Some(authority.node),
            _ => None,
        })
        .ok_or("history_predecessor_initial_proof_missing")?;
    let install = array(&watch["installations"]).first().ok_or(invalid)?;
    if install["kind"] != "predecessor"
        || install["number"] != 1
        || install["attempt"] != 0
        || install["flush"] != "durable"
        || transition(install, &install["image"]["prefix"]).ok() != Some(position)
        || completion["attempt"] != 0
        || path.proof_context.as_deref() != Some(context)
        || !super::valid_replica_roles(&roles, owner, super::CLEAN_BACKUPS, None)
        || path
            .predecessor_read
            .as_ref()
            .is_some_and(|read| read.prefix != prefix)
        || path
            .replication
            .as_ref()
            .is_some_and(|cut| cut.prior != Some(prefix))
    {
        return Err(invalid);
    }
    let acks = completion["acks"]
        .as_array()
        .ok_or("history_predecessor_ack_missing")?;
    if acks.len() > roles.backups.len()
        || acks.iter().zip(&roles.backups).any(|(ack, role)| {
            ack["replica"] != json!(role) || ack["version"] != 2 || ack["prefix"] != json!(prefix)
        })
    {
        return Err("history_predecessor_ack_mismatch");
    }
    let sent = match completion["proposal"].as_str() {
        Some("admitted" | "runtime_unknown") => true,
        Some("not_entered" | "refused") => false,
        _ => return Err("history_predecessor_proposal_missing"),
    };
    if sent && acks.len() != roles.backups.len() {
        return Err("history_predecessor_ack_missing");
    }
    let outcome = completion["outcome"]
        .as_str()
        .ok_or("history_predecessor_outcome_mismatch")?;
    // The server reports how the completion ended. Only a dropped call leaves
    // none of the two results, and it can be dropped only while it waits.
    let cancelled = matches!(
        path.events.as_slice(),
        [.., wait, end] if wait.step() == ("prepare", "started")
            && end.step() == ("decision", "cancelled")
    );
    let waits = outcome == "certified"
        || outcome == "unknown"
            && matches!(
                completion["proposal"].as_str(),
                Some("not_entered" | "admitted")
            );
    let reported = path.events.iter().any(|event| {
        matches!(
            event.step(),
            ("prepare", "predecessor_failed" | "predecessor_finished")
        )
    });
    if !(reported || cancelled && waits) {
        return Err("history_predecessor_result_missing");
    }
    Ok(Some(PredecessorWitness {
        position,
        lower,
        sent,
        outcome,
        roles,
    }))
}

pub(super) fn failed_flush_installation(path: &PutPath) -> Option<Transition> {
    if path.replication.is_some() {
        return None;
    }
    let [.., flush, decision] = path.events.as_slice() else {
        return None;
    };
    if flush.step() != ("local_flush", "failed") || decision.step() != ("decision", "ambiguous") {
        return None;
    }
    let watch = path.continuity.as_ref()?;
    let installations = array(&watch["installations"]);
    let install = installations.last()?;
    if install["kind"] != "write"
        || install["number"] != installations.len()
        || install["attempt"] != 0
        || install["flush"] != "failed"
    {
        return None;
    }
    transition(install, &install["image"]["prefix"]).ok()
}

fn predecessor(
    row: &ServerRow<PutPath>,
    invocation: &InvocationRows,
    writer: &Writer<'_>,
    installed: Option<Transition>,
    ledger: &Ledger<'_>,
) -> Result<Option<Transition>, &'static str> {
    let path = &row.record;
    let Some(witness) = predecessor_witness(path, invocation)? else {
        if path.predecessor_read.is_some()
            || path
                .events
                .iter()
                .any(|row| row.step() == ("prepare", "predecessor_finished"))
        {
            return Err("history_predecessor_completion_missing");
        }
        return Ok(None);
    };
    let PredecessorWitness {
        position,
        lower,
        sent,
        outcome,
        roles,
    } = witness;
    let prefix = position.0;
    if installed != Some(position) || roles != writer.roles {
        return Err("history_predecessor_completion_mismatch");
    }
    let certified = ledger
        .certified
        .get(&prefix.digest)
        .filter(|effect| effect.prefix == prefix);
    match outcome {
        "certified"
            if certified.is_some_and(|effect| {
                // This line comes from the independently matched PUT_RAFT and
                // EPOCH history of the process that completed the PUT.
                effect.member_lines[usize::from(row.member_slot)]
                    .is_some_and(|line| line < row.line)
                    && path
                        .predecessor_read
                        .as_ref()
                        .and_then(|read| read.proof_index)
                        .is_none_or(|proof| effect.index <= proof)
            }) => {}
        "unknown"
            if path.predecessor_read.is_none()
                && !path
                    .events
                    .iter()
                    .any(|row| row.step() == ("prepare", "predecessor_finished")) => {}
        "refused" if !sent && path.predecessor_read.is_none() => {}
        _ => return Err("history_predecessor_outcome_mismatch"),
    }
    Ok((sent && certified.is_none_or(|effect| lower < effect.index)).then_some(position))
}

fn path_evidence(
    row: &ServerRow<PutPath>,
    invocation: &InvocationRows,
    writer: &Writer<'_>,
    request: &ClientRequest,
    call: &mut Call,
    ledger: &mut Ledger<'_>,
) -> Result<(), &'static str> {
    let path = &row.record;
    writer.check_roles(path)?;
    let watch = path.continuity.as_ref().unwrap_or(&Value::Null);
    if watch
        .get("installations")
        .is_some_and(|rows| !rows.is_array())
    {
        return Err("history_invalid_installations");
    }
    let mut expected = Vec::new();
    let mut durable = BTreeMap::new();
    let mut predecessor_install = None;
    let mut write = None;
    let mut current = None;
    let mut attempts = BTreeSet::new();
    for row in array(&watch["installations"]) {
        let invalid = "history_invalid_install_attempt";
        let (prefix, prior) = transition(row, &row["image"]["prefix"])?;
        let prior = prior.ok_or("history_install_prior_missing")?;
        if prior.partition != writer.key.partition.value()
            || ledger
                .certified
                .get(&prior.digest)
                .is_none_or(|effect| effect.prefix != prior)
        {
            return Err("history_install_prior_mismatch");
        }
        let position = (prefix, Some(prior));
        let attempt = row["attempt"].as_u64().ok_or(invalid)?;
        let image = match row["kind"].as_str() {
            Some("predecessor") if attempt == 0 && expected.is_empty() => {
                predecessor_install = Some(position);
                ledger
                    .originals
                    .get(&prefix.digest)
                    .filter(|(known, _)| *known == position)
                    .map(|(_, image)| image.clone())
                    .ok_or("history_predecessor_without_original")?
            }
            Some("write") if attempt == 0 && write.is_none() => {
                write = Some(position);
                let epoch = path
                    .replication
                    .as_ref()
                    .map(|cut| cut.prefix.epoch)
                    .or_else(|| {
                        path.events
                            .iter()
                            .rev()
                            .find(|row| row.step() == ("authority", "accepted"))
                            .and_then(|row| row.epoch)
                    })
                    .ok_or("history_install_epoch_missing")?;
                writer.image(request, epoch, Some(prior))
            }
            Some("continuation") if attempt > 0 && attempts.insert(attempt) => {
                let continuation = path
                    .continuations
                    .iter()
                    .find(|cut| cut.attempt == attempt)
                    .ok_or(invalid)?;
                let installed = current.ok_or(invalid)?;
                let prepared = continuation.prepared.as_ref().ok_or(invalid)?;
                if continuation.installed != installed
                    || continuation.prior != Some(prior)
                    || write.is_none_or(|(_, original_prior)| original_prior != Some(prior))
                    || prepared.prefix.epoch <= continuation.installed.epoch
                {
                    return Err("history_continuation_install_mismatch");
                }
                writer.image(request, prepared.epoch, Some(prior))
            }
            _ => return Err(invalid),
        };
        image_matches(&row["image"], &image)?;
        if row["kind"] != "predecessor" {
            current = Some(prefix);
            call.installed.push(position);
            ledger
                .originals
                .entry(prefix.digest)
                .or_insert((position, image.clone()));
            if row["flush"] == "durable" {
                durable.insert(attempt, position);
            }
        }
        expected.push(image);
    }
    inspect_images(&json!(path), &expected)?;
    if path
        .replication
        .as_ref()
        .is_some_and(|cut| durable.get(&0) != Some(&(cut.prefix, cut.prior)))
    {
        return Err("history_replication_install_mismatch");
    }
    for cut in &path.continuations {
        if let Some(prepared) = &cut.prepared {
            let replaced = prepared.prefix != cut.installed;
            if replaced != attempts.contains(&cut.attempt)
                || replaced && !prefix_follows(prepared.prefix, cut.prior)
                || !replaced && cut.durable
            {
                return Err("history_continuation_install_mismatch");
            }
        }
    }
    let mut attempt = 0;
    for event in &path.events {
        match event.step() {
            ("continuation", "retain" | "reinstall") => attempt += 1,
            ("proposal", "admitted" | "runtime_unknown") => {
                let (_, &(prefix, _)) = durable
                    .range(..=attempt)
                    .next_back()
                    .ok_or("history_proposal_without_durable_install")?;
                if attempt > 0
                    && path
                        .continuations
                        .iter()
                        .find(|cut| cut.attempt == attempt)
                        .and_then(|cut| cut.prepared.as_ref())
                        .is_none_or(|cut| cut.prefix != prefix)
                {
                    return Err("history_continuation_proposal_mismatch");
                }
                call.submitted.push(prefix);
            }
            _ => {}
        }
    }
    let proposal = &watch["proposal"];
    for proposal in array(&watch["proposals"])
        .iter()
        .chain((proposal["entered"] == true).then_some(proposal))
    {
        let (prefix, prior) = transition(proposal, &proposal["prefix"])?;
        if !call.submitted.contains(&prefix) || !call.installed.contains(&(prefix, prior)) {
            return Err("history_proposal_install_mismatch");
        }
    }
    for delivery in physical_redeliveries(watch)? {
        let hashes = redelivery_hashes(delivery.prefix);
        if (delivery.command_id_sha256, delivery.entry_sha256) != hashes
            || !call.submitted.contains(&delivery.prefix)
            || !call.installed.contains(&(delivery.prefix, delivery.prior))
        {
            return Err("history_redelivery_install_mismatch");
        }
    }
    for invalidation in array(&watch["invalidations"]) {
        let position = transition(invalidation, &invalidation["prefix"])?;
        if !call.submitted.contains(&position.0) || !call.installed.contains(&position) {
            return Err("history_invalid_proposal_invalidation");
        }
        let transition = &invalidation["transition"];
        let cut = &transition["cut"];
        let applied = cut["index"]
            .as_u64()
            .and_then(|index| ledger.epochs.get(&(row.member_slot, index)))
            .ok_or("history_invalidation_apply_missing")?;
        if transition["previous_phase"] != "proposed"
            || transition["phase"] != "proposal_expired"
            || transition["affects_partition"] != false
            || applied["result"] != "changed"
            || applied["before"] != position.0.epoch
            || cut["index"] != cut["applied"]
            || cut["node"] != applied["node"]
            || cut["epoch"] != applied["epoch"]
            || cut["configuration_index"] != applied["config"]
            || transition["command"] != applied["kind"]
        {
            return Err("history_invalidation_apply_mismatch");
        }
        call.invalidated.push(position.0);
    }
    call.predecessor = predecessor(row, invocation, writer, predecessor_install, ledger)?;
    Ok(())
}

fn call_error(reason: &str, slot: u8, seq: u64, id: Option<Invocation>) -> Value {
    json!({"error":reason,"writer_slot":slot,"seq":seq,"call":id})
}

pub(super) fn validate(
    root: &Path,
    registration: &Registration,
    nodes: [u64; 3],
    invocations: &OwnerRecords,
    epochs: &[ServerRow<Value>],
    mut report: Value,
) -> Result<Value, Value> {
    let fixture = &registration.fixture;
    let keys = [
        (&fixture["copy"], "copy"),
        (&fixture["ranking"], "ranking/1"),
        (&fixture["writers"][0], "writer/1"),
        (&fixture["writers"][1], "writer/2"),
    ]
    .map(|(seed, kind)| {
        Key::read(seed, registration.profile, kind)
            .map_err(|reason| json!({"error":reason,"partition":seed["partition"]}))
    });
    let [copy, ranking, first, second] = keys;
    let copy = copy?;
    let ranking = ranking?;
    let first = first?;
    let second = second?;
    if registration.profile == super::history::HistoryProfile::V2 {
        use super::super::super::{placement_members, RendezvousClusterOwnership};
        use hydracache::ClusterReplicationStrategy;
        let members = placement_members(&registration.members);
        for (key, seed, slots, value) in [
            (
                &copy,
                &fixture["copy"],
                [0, 1],
                vec![0x5a; super::super::SEED_BYTES],
            ),
            (
                &ranking,
                &fixture["ranking"],
                [1, 2],
                b"m3-ranking-1-seed".to_vec(),
            ),
            (
                &first,
                &fixture["writers"][0],
                [1, 2],
                b"m3-writer-1-seed".to_vec(),
            ),
            (
                &second,
                &fixture["writers"][1],
                [2, 1],
                b"m3-writer-2-seed".to_vec(),
            ),
        ] {
            let placement = RendezvousClusterOwnership
                .replicas_for_key(&format!("partition-{}", key.partition.value()), &members, 2)
                .unwrap();
            if seed["slots"] != json!(slots)
                || seed["ttl_ms"] != Value::Null
                || seed["value_sha256"] != sha256_hex(&value)
                || placement.primary != members[slots[0]].node_id
                || placement.backups != [members[slots[1]].node_id.clone()]
            {
                return Err(
                    json!({"error":"history_invalid_fixture_placement","partition":key.partition.value()}),
                );
            }
        }
        if fixture["writers"][0]["writer_slot"] != 1 || fixture["writers"][1]["writer_slot"] != 2 {
            return Err(json!({"error":"history_invalid_writer_slots"}));
        }
    }
    let mut keys = [Some(first), Some(second)];
    let mut ledger = Ledger::new(epochs);
    let (indexes, effects): (Vec<_>, Vec<_>) = ledger.read_effects(&report)?.into_iter().unzip();
    let mut calls = Vec::new();
    let mut refused = Vec::new();
    let mut order = BTreeMap::new();
    for (number, &attempts) in registration.writer_attempts.iter().enumerate() {
        let Some(attempts) = attempts else { continue };
        let slot = (number + 1) as u8;
        let key = keys[number].take().unwrap();
        let owner = usize::from(slot);
        let backup = usize::from(super::writer_ingress(slot, true));
        let role = |slot: usize| Role {
            node: nodes[slot],
            generation: 1,
        };
        let writer = Writer {
            slot,
            key,
            owner: &registration.members[owner],
            backups: vec![&registration.members[backup]],
            roles: Roles {
                owner: role(owner),
                backups: vec![role(backup)],
            },
        };
        let file = std::fs::File::open(root.join(format!("writer-{slot}.jsonl")))
            .map_err(|_| call_error("history_writer_receipts_missing", slot, 0, None))?;
        let mut rows = 0;
        let mut seen = BTreeSet::new();
        for line in BufReader::new(file).lines() {
            rows += 1;
            let invalid = || call_error("history_invalid_writer_receipt", slot, rows, None);
            let row: Value =
                serde_json::from_str(&line.map_err(|_| invalid())?).map_err(|_| invalid())?;
            let expected = writer.value(rows);
            let generation = super::writer_generation(slot);
            if row["seq"] != rows
                || row["writer_slot"] != slot
                || row["partition"] != writer.key.partition.value()
                || row["value_sha256"] != sha256_hex(expected.as_bytes())
                || row["connection_generation"] != generation
            {
                return Err(invalid());
            }
            let applied = match row["outcome"].as_str() {
                Some("applied") => true,
                Some("rejected" | "sdk_error" | "local_timeout") => false,
                _ => return Err(invalid()),
            };
            let rejected = row["sdk_peer_rejected"] == true;
            let decoded = row
                .get("sdk_response_decoded")
                .map(|value| value.as_bool().ok_or_else(invalid))
                .transpose()?;
            let Some(correlation) = row["correlation"].as_u64() else {
                if applied
                    || rejected
                    || decoded == Some(true)
                    || row["outcome"] == "rejected"
                    || !row["correlation"].is_null()
                {
                    return Err(invalid());
                }
                continue;
            };
            if correlation == 0 || !seen.insert(correlation) {
                return Err(invalid());
            }
            let id = (generation, correlation);
            if registration.profile == super::history::HistoryProfile::V2 {
                if decoded.is_none() {
                    return Err(invalid());
                }
                order.insert(id, (slot, rows));
            }
            let error = |reason| call_error(reason, slot, rows, Some(id));
            let invalid_call = |detail| {
                json!({
                    "error":"history_invalid_writer_call","detail":detail,
                    "writer_slot":slot,"seq":rows,"call":id
                })
            };
            if decoded == Some(false) && (applied || rejected || row["outcome"] == "rejected") {
                return Err(invalid_call("missing_sdk_response"));
            }
            let invocation = invocations.get(&id);
            let mut definite_refusal = false;
            if !applied {
                let attempt = WriterAttempt {
                    writer_slot: slot,
                    partition: writer.key.partition.value(),
                    seq: rows,
                    outcome: row["outcome"].as_str().ok_or_else(invalid)?,
                    error_code: row["error_code"].as_str(),
                    retry_advice: row["retry_advice"].as_str(),
                    peer_rejected: rejected,
                    value_sha256: row["value_sha256"].as_str(),
                };
                let empty = InvocationRows::default();
                let result =
                    if attempt.outcome == "sdk_error" && !rejected && !attempt.expired_locally() {
                        Err("sdk_error_without_peer_refusal")
                    } else {
                        validate_traced_attempt(
                            attempt,
                            invocation.unwrap_or(&empty),
                            Some(&nodes),
                            CLEAN_BACKUPS,
                            registration.forward,
                        )
                    };
                let validated = result.map_err(invalid_call)?;
                definite_refusal = rejected
                    && !attempt.expired_locally()
                    && (matches!(validated, super::ServerValidation::RouteRefused(_))
                        || invocation.is_some_and(|rows| {
                            !rows
                                .forwarded
                                .as_ref()
                                .is_some_and(|hop| hop.response_unknown())
                                && rows
                                    .put_path
                                    .last()
                                    .and_then(|path| path.record.events.last())
                                    .is_some_and(|event| {
                                        matches!(
                                            event.step(),
                                            ("decision", "before_apply" | "refused")
                                        )
                                    })
                        }));
            }
            let mut call = Call {
                id,
                applied,
                installed: Vec::new(),
                submitted: Vec::new(),
                invalidated: Vec::new(),
                predecessor: None,
            };
            if let Some(invocation) = invocation {
                match invocation.put_path.as_slice() {
                    [path] => path_evidence(
                        path,
                        invocation,
                        &writer,
                        &writer.request(&expected),
                        &mut call,
                        &mut ledger,
                    )
                    .map_err(error)?,
                    [] if !applied => {}
                    _ => return Err(error("history_invalid_owner_paths")),
                }
            } else if applied {
                return Err(error("history_missing_successful_owner_path"));
            }
            if definite_refusal && call.submitted.is_empty() {
                refused.push((slot, rows));
            }
            calls.push(call);
        }
        if rows != attempts {
            return Err(call_error(
                "history_writer_attempt_count_mismatch",
                slot,
                rows,
                None,
            ));
        }
    }
    let seen: BTreeSet<_> = calls.iter().map(|call| call.id).collect();
    if let Some(id) = invocations.keys().find(|id| !seen.contains(id)) {
        return Err(json!({"error":"history_call_without_writer_receipt","call":id}));
    }
    let origins = assign_effects(&calls, &effects).map_err(|reason| json!({"error":reason}))?;
    if registration.profile == super::history::HistoryProfile::V2 {
        let mut previous = [0; 2];
        for (&index, origin) in indexes.iter().zip(&origins) {
            let id = match origin {
                EffectOrigin::OwnProposal(id)
                | EffectOrigin::CompletedBySuccessor { original: id, .. } => id,
            };
            let (slot, seq) = order[id];
            let prior = &mut previous[usize::from(slot - 1)];
            if seq <= *prior {
                return Err(
                    json!({"error":"history_writer_effect_order","writer_slot":slot,
                    "seq":seq,"previous_seq":*prior,"index":index}),
                );
            }
            *prior = seq;
        }
    }
    report["put_effect_origins"] = json!(indexes
        .into_iter()
        .zip(origins)
        .map(|(index, origin)| json!({"index":index,"origin":origin}))
        .collect::<Vec<_>>());
    if registration.profile == super::history::HistoryProfile::V2 {
        report["definite_refusals"] = json!(refused);
    }
    Ok(report)
}

#[cfg(test)]
#[path = "imap_m3_put_history_tests.rs"]
mod tests;
