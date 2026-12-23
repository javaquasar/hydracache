//! Finite, deterministic OD-7 plans. Partition placement comes from an observed
//! fixture topology. Logical slots never depend on reply or worker order.

use std::collections::{BTreeMap, BTreeSet};

use hydracache_server::imap_replicated_read::D2_PARTITION_COUNT;
use serde::{Deserialize, Serialize};

pub(super) const PARTITIONS: usize = D2_PARTITION_COUNT.get() as usize;
const WIDTH: usize = 8;
const KEY_SEARCH_LIMIT: usize = 400_000;
pub(super) const SLOT_LIMIT: usize = 100_000;

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(super) struct Member {
    pub(super) node_id: String,
    pub(super) generation: u64,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
pub(super) struct Placement {
    pub(super) members: Vec<Member>,
    pub(super) leader: crate::imap_od7_read_refusal::Leader,
    pub(super) primary: Vec<usize>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Operation {
    Get,
    Put,
    Delete,
    CompareAndSet,
    RemoveAndRestore,
    BatchPut,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
pub(super) struct Slot {
    pub(super) id: usize,
    pub(super) owner: usize,
    pub(super) endpoint: usize,
    pub(super) partitions: Vec<usize>,
    pub(super) operation: Operation,
    pub(super) use_index: u64,
    pub(super) predecessors: Vec<usize>,
}

#[derive(Debug, Serialize)]
pub(super) struct CellPlan<'a> {
    pub(super) family: &'a str,
    pub(super) route: &'a str,
    pub(super) payload_bytes: usize,
    pub(super) seed: u64,
    pub(super) phase: &'a str,
    pub(super) placement: &'a Placement,
    pub(super) keys: Vec<Vec<String>>,
    pub(super) slots: Vec<Slot>,
}

impl<'a> CellPlan<'a> {
    pub(super) fn build(
        placement: &'a Placement,
        (family, route, payload_bytes): (&'a str, &'a str, usize),
        phase: &'a str,
        seed: u64,
        count: usize,
    ) -> Result<Self, String> {
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        crate::imap_od7::idle_guard::entering(crate::imap_od7::idle_guard::Path::Plan);
        if placement.primary.len() != PARTITIONS
            || placement.members.len() != 3
            || placement.primary.iter().any(|&owner| owner >= 3)
            || !super::FAMILIES.contains(&family)
            || !super::ENDPOINTS.contains(&route)
            || !super::PAYLOADS.contains(&payload_bytes)
            || !(1..=SLOT_LIMIT).contains(&count)
        {
            return Err("invalid OD-7 plan inputs or slot limit exceeded".into());
        }
        let mut order: Vec<_> = (0..PARTITIONS).collect();
        order.sort_unstable_by_key(|&partition| (partition_rank(seed, partition), partition));
        let groups = if family == "bulk_group" {
            bulk_groups(&order, &placement.primary, count)?
        } else {
            order
                .iter()
                .cycle()
                .take(count)
                .map(|&id| vec![id])
                .collect()
        };
        let mut last = [None; PARTITIONS];
        let mut uses = [0; PARTITIONS];
        let mut slots = Vec::with_capacity(count);
        for (id, partitions) in groups.into_iter().enumerate() {
            let first = partitions[0];
            let owner = placement.primary[first];
            let endpoint = if route == "owner" {
                owner
            } else {
                (owner + 1) % 3
            };
            let use_index = uses[first];
            let operation = match family {
                "read" => Operation::Get,
                "write" if use_index % 2 == 0 => Operation::Delete,
                "write" => Operation::Put,
                "conditional" if id % 4 == 3 => Operation::RemoveAndRestore,
                "conditional" => Operation::CompareAndSet,
                "bulk_group" => Operation::BatchPut,
                _ => unreachable!("checked family"),
            };
            let predecessors = if operation == Operation::Get {
                Vec::new()
            } else {
                partitions
                    .iter()
                    .filter_map(|&p| last[p].replace(id))
                    .collect::<BTreeSet<_>>()
                    .into_iter()
                    .collect()
            };
            for &partition in &partitions {
                uses[partition] += 1;
            }
            slots.push(Slot {
                id,
                owner,
                endpoint,
                partitions,
                operation,
                use_index,
                predecessors,
            });
        }
        let keys_per_partition = if family == "bulk_group" { 2 } else { 1 };
        let keys = discover(
            &format!("od7-h32-{seed}-{family}-{route}-{payload_bytes}-{phase}"),
            keys_per_partition,
            KEY_SEARCH_LIMIT,
        )?;
        Ok(Self {
            family,
            route,
            payload_bytes,
            seed,
            phase,
            placement,
            keys,
            slots,
        })
    }

    pub(super) fn digest(&self) -> String {
        crate::sha256_hex(&serde_json::to_vec(self).expect("serializable plan"))
    }
}

// FNV-1a on fixed-width big-endian fixture inputs. The server independently
// determines a key's real partition with ReplicaReadScope.
fn partition_rank(seed: u64, partition: usize) -> u64 {
    let mut bytes = [0; 12];
    bytes[..4].copy_from_slice(&(partition as u32).to_be_bytes());
    bytes[4..].copy_from_slice(&seed.to_be_bytes());
    hydracache::fnv1a64_bytes(&bytes)
}

fn discover(prefix: &str, width: usize, limit: usize) -> Result<Vec<Vec<String>>, String> {
    let scope = crate::fixture_imap_scope();
    let mut keys = (0..PARTITIONS)
        .map(|_| Vec::with_capacity(width))
        .collect::<Vec<_>>();
    let mut remaining = PARTITIONS * width;
    for candidate in 0..limit {
        let key = format!("{prefix}-{candidate}");
        let partition = scope
            .locate(key.as_bytes().to_vec())
            .map_err(|error| error.to_string())?
            .0
            .value();
        let keyset = &mut keys[partition as usize];
        if keyset.len() < width {
            keyset.push(key);
            remaining -= 1;
            if remaining == 0 {
                return Ok(keys);
            }
        }
    }
    let missing: Vec<_> = keys
        .iter()
        .enumerate()
        .filter(|(_, group)| group.len() < width)
        .map(|(partition, group)| (partition, width - group.len()))
        .collect();
    Err(format!(
        "bounded key discovery exhausted, missing {missing:?}"
    ))
}

fn bulk_groups(order: &[usize], owners: &[usize], count: usize) -> Result<Vec<Vec<usize>>, String> {
    let mut by_owner: [Vec<usize>; 3] = Default::default();
    for &partition in order {
        by_owner[owners[partition]].push(partition);
    }
    let lengths = by_owner.each_ref().map(Vec::len);
    if lengths.iter().any(|&length| length < WIDTH) {
        return Err(format!(
            "bulk owners need eight distinct partitions: {lengths:?}"
        ));
    }
    let items = count * WIDTH;
    let quota = items / PARTITIONS;
    let extra = items % PARTITIONS;
    // Enumerate each feasible modulo-8 remainder, distributed evenly
    // across each owner's partitions and exhaustively checked.
    let minimum = lengths.map(|n| (WIDTH - (n * quota) % WIDTH) % WIDTH);
    let mut chosen = None;
    for a in (minimum[0]..=lengths[0].min(extra)).step_by(WIDTH) {
        for b in (minimum[1]..=lengths[1].min(extra - a)).step_by(WIDTH) {
            let c = extra - a - b;
            if c > lengths[2] || c % WIDTH != minimum[2] {
                continue;
            }
            let distance = [a, b, c]
                .into_iter()
                .zip(lengths)
                .map(|(r, n)| (r * PARTITIONS).abs_diff(extra * n))
                .sum::<usize>();
            if chosen.is_none_or(|(best, _)| distance < best) {
                chosen = Some((distance, [a, b, c]));
            }
        }
    }
    let (_, extras) = chosen.ok_or_else(|| {
        format!("cannot pack {items} bulk pairs into owner groups, sizes {lengths:?}")
    })?;
    let quotas = std::array::from_fn::<_, 3, _>(|i| (lengths[i] * quota + extras[i]) / WIDTH);
    let mut issued = [0; 3];
    let mut groups = Vec::with_capacity(count);
    for _ in 0..count {
        let owner = (0..3)
            .filter(|&i| issued[i] < quotas[i])
            .min_by(|&a, &b| ((issued[a] + 1) * quotas[b]).cmp(&((issued[b] + 1) * quotas[a])))
            .ok_or("incomplete owner quotas")?;
        let start = issued[owner] * WIDTH;
        groups.push(
            (start..start + WIDTH)
                .map(|i| by_owner[owner][i % lengths[owner]])
                .collect(),
        );
        issued[owner] += 1;
    }
    validate_bulk(&groups, owners, count)?;
    Ok(groups)
}

fn validate_bulk(groups: &[Vec<usize>], owners: &[usize], count: usize) -> Result<(), String> {
    if groups.len() != count {
        return Err("incomplete bulk schedule".into());
    }
    let mut visits = [0; PARTITIONS];
    for group in groups {
        if group.len() != WIDTH || group.iter().any(|&p| p >= PARTITIONS) {
            return Err("bulk group width or partition".into());
        }
        if group.iter().any(|&p| owners[p] != owners[group[0]])
            || group.iter().collect::<BTreeSet<_>>().len() != WIDTH
        {
            return Err("bulk group repeats a partition or crosses owners".into());
        }
        for &partition in group {
            visits[partition] += 1;
        }
    }
    let quota = count * WIDTH / PARTITIONS;
    if visits.into_iter().any(|n| n < quota || n > quota + 1) {
        return Err("bulk partition quota violated".into());
    }
    Ok(())
}

/// Join the three observations without assuming a partition owner from a hash.
fn combine_primaries(reports: &[Vec<usize>]) -> Result<Vec<usize>, String> {
    let mut primary = vec![None; PARTITIONS];
    for (owner, partitions) in reports.iter().enumerate() {
        for &partition in partitions {
            let slot = primary
                .get_mut(partition)
                .ok_or("partition outside fixture range")?;
            if slot.replace(owner).is_some() {
                return Err(format!("multiple primaries for partition {partition}"));
            }
        }
    }
    primary
        .into_iter()
        .enumerate()
        .map(|(p, member)| member.ok_or_else(|| format!("no primary for partition {p}")))
        .collect()
}

#[derive(Deserialize)]
struct Overview {
    leader: Option<crate::imap_od7_read_refusal::Leader>,
    members: Vec<Member>,
}

#[derive(Deserialize)]
struct Page {
    complete: bool,
    observation_epoch: u64,
    observation_sequence: u64,
    partitions: Vec<Observation>,
    next_after: Option<usize>,
}

#[derive(Deserialize)]
struct Observation {
    id: usize,
    local_primary: bool,
}

pub(super) async fn observe(
    http: &reqwest::Client,
    addresses: &[std::net::SocketAddr],
    names: &[String],
) -> Result<Placement, String> {
    if addresses.len() != 3 || names.len() != 3 {
        return Err("need three fixture admin endpoints".into());
    }
    let observations =
        futures_util::future::try_join_all(addresses.iter().map(|&addr| observe_node(http, addr)))
            .await?;
    let (leader, roster, _) = &observations[0];
    if leader.epoch == 0
        || !names.contains(&leader.node_id)
        || observations
            .iter()
            .any(|(local, members, _)| local != leader || members != roster)
    {
        return Err("members disagree on placement authority".into());
    }
    let members = names
        .iter()
        .map(|name| {
            roster
                .get(name)
                .cloned()
                .ok_or("missing fixture member generation")
        })
        .collect::<Result<Vec<_>, _>>()?;
    if roster.len() != 3 || members.iter().any(|member| member.generation == 0) {
        return Err("invalid fixture member roster".into());
    }
    let reports = observations
        .iter()
        .map(|(_, _, primary)| primary.clone())
        .collect::<Vec<_>>();
    Ok(Placement {
        members,
        leader: leader.clone(),
        primary: combine_primaries(&reports)?,
    })
}

async fn observe_node(
    http: &reqwest::Client,
    addr: std::net::SocketAddr,
) -> Result<
    (
        crate::imap_od7_read_refusal::Leader,
        BTreeMap<String, Member>,
        Vec<usize>,
    ),
    String,
> {
    let url = format!("http://{addr}{}", crate::ADMIN_CLUSTER_OVERVIEW_PATH);
    let overview: Overview = fetch(http.get(url)).await?;
    let leader = overview.leader.ok_or("fixture has no leader")?;
    let base = format!("http://{addr}{}?limit=64", crate::MANAGEMENT_IMAP_PATH);
    // Publication may move between requests. Restart pagination on 409
    // without joining rows from different observations.
    for _ in 0..8 {
        let mut expected = 0;
        let mut next = None;
        let mut sequence = None;
        let mut primary = Vec::new();
        loop {
            let url = match (next, sequence) {
                (Some(after), Some(seq)) => format!("{base}&after={after}&sequence={seq}"),
                _ => base.clone(),
            };
            let response = crate::w10h_admin(http.get(url))
                .send()
                .await
                .map_err(|_| "IMap placement request failed")?;
            if response.status() == reqwest::StatusCode::CONFLICT {
                break;
            }
            let page: Page = response
                .error_for_status()
                .map_err(|_| "IMap placement refused")?
                .json()
                .await
                .map_err(|_| "invalid IMap placement evidence")?;
            if !page.complete
                || page.observation_epoch != leader.epoch
                || sequence.is_some_and(|seq| seq != page.observation_sequence)
            {
                return Err("IMap placement evidence is incomplete or has stale authority".into());
            }
            sequence = Some(page.observation_sequence);
            for row in page.partitions {
                if row.id != expected || row.id >= PARTITIONS {
                    return Err(
                        "IMap placement page contains a missing or invalid partition".into(),
                    );
                }
                expected += 1;
                if row.local_primary {
                    primary.push(row.id);
                }
            }
            if let Some(after) = page.next_after {
                if expected == 0
                    || after != expected - 1
                    || next.is_some_and(|last| last >= after)
                    || expected >= PARTITIONS
                {
                    return Err("invalid placement page cursor".into());
                }
                next = Some(after);
            } else if expected == PARTITIONS {
                let roster = overview
                    .members
                    .into_iter()
                    .map(|m| (m.node_id.clone(), m))
                    .collect();
                return Ok((leader, roster, primary));
            } else {
                return Err("IMap placement pages ended early".into());
            }
        }
    }
    Err("IMap placement observation changed on eight pagination attempts".into())
}

async fn fetch<T: serde::de::DeserializeOwned>(
    request: reqwest::RequestBuilder,
) -> Result<T, String> {
    request
        .send()
        .await
        .map_err(|_| "fixture overview request failed")?
        .error_for_status()
        .map_err(|_| "fixture overview refused")?
        .json()
        .await
        .map_err(|_| "invalid fixture overview".into())
}

#[cfg(test)]
pub(super) fn model(lengths: [usize; 3]) -> Placement {
    let members = ["alpha", "beta", "gamma"]
        .into_iter()
        .map(|name| Member {
            node_id: name.into(),
            generation: 1,
        })
        .collect();
    Placement {
        members,
        leader: crate::imap_od7_read_refusal::Leader {
            node_id: "alpha".into(),
            term: 7,
            epoch: 3,
        },
        primary: lengths
            .into_iter()
            .enumerate()
            .flat_map(|(i, n)| std::iter::repeat_n(i, n))
            .collect(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn h32_all_cells_have_exact_quotas_and_stable_schedules() {
        let placement = model([96, 85, 90]);
        let other = model([71, 109, 91]);
        let vector = CellPlan::build(
            &placement,
            ("bulk_group", "owner", 128),
            "audit",
            75_007,
            10_000,
        )
        .unwrap();
        assert_eq!(
            vector.digest(),
            "da92583403203326f251ad973ca06f1678b59a6fe2d6e9154d01e75902592998"
        );
        let scope = crate::fixture_imap_scope();
        let destination =
            std::env::var_os("HYDRACACHE_OD7_H32_EXPORT_DIR").map(std::path::PathBuf::from);
        for &family in &super::super::FAMILIES {
            for &route in &super::super::ENDPOINTS {
                for &size in &super::super::PAYLOADS {
                    let cell = (family, route, size);
                    let plan = CellPlan::build(&placement, cell, "audit", 75_007, 10_000).unwrap();
                    assert_eq!(
                        plan.digest(),
                        CellPlan::build(&placement, cell, "audit", 75_007, 10_000)
                            .unwrap()
                            .digest()
                    );
                    let mut counts = [0; PARTITIONS];
                    let mut restores = 0;
                    let mut distinct = BTreeSet::new();
                    for (partition, keys) in plan.keys.iter().enumerate() {
                        assert_eq!(keys.len(), if family == "bulk_group" { 2 } else { 1 });
                        for key in keys {
                            assert!(distinct.insert(key));
                            assert_eq!(
                                scope.locate(key.as_bytes().to_vec()).unwrap().0.value() as usize,
                                partition
                            );
                        }
                    }
                    let mut last = [None; PARTITIONS];
                    for slot in &plan.slots {
                        assert_eq!(
                            slot.endpoint,
                            if route == "owner" {
                                slot.owner
                            } else {
                                (slot.owner + 1) % 3
                            }
                        );
                        let expected: BTreeSet<_> =
                            slot.partitions.iter().filter_map(|&p| last[p]).collect();
                        assert_eq!(
                            slot.predecessors.iter().copied().collect::<BTreeSet<_>>(),
                            expected
                        );
                        assert_eq!(
                            slot.partitions.len(),
                            if family == "bulk_group" { 8 } else { 1 }
                        );
                        assert_eq!(slot.use_index, counts[slot.partitions[0]]);
                        for &p in &slot.partitions {
                            assert_eq!(placement.primary[p], slot.owner);
                            assert_eq!(
                                plan.keys[p].len(),
                                if family == "bulk_group" { 2 } else { 1 }
                            );
                            counts[p] += 1;
                            if slot.operation != Operation::Get {
                                last[p] = Some(slot.id);
                            }
                        }
                        if slot.operation == Operation::RemoveAndRestore {
                            restores += 1;
                        }
                    }
                    let (lo, hi, extras) = if family == "bulk_group" {
                        (295, 296, 55)
                    } else {
                        (36, 37, 244)
                    };
                    assert_eq!(counts.iter().filter(|&&n| n == hi).count(), extras);
                    assert!(counts.into_iter().all(|n| n == lo || n == hi));
                    assert_eq!(restores, if family == "conditional" { 2_500 } else { 0 });
                    assert_ne!(
                        plan.digest(),
                        CellPlan::build(&other, cell, "audit", 75_008, 10_001)
                            .unwrap()
                            .digest()
                    );
                    if let Some(dir) = &destination {
                        super::super::save_sidecar(
                            dir.join(format!("{family}-{route}-{size}.json")),
                            &plan,
                        );
                    }
                    println!(
                        "{family}/{route}/{size} plan {} quota={lo}..{hi} restores={restores}",
                        plan.digest()
                    );
                }
            }
        }
    }

    #[test]
    fn h32_rejects_bad_placement_and_bulk_shapes() {
        let p = model([96, 85, 90]);
        let owners = &p.primary;
        let reports: Vec<Vec<_>> = (0..3)
            .map(|i| (0..PARTITIONS).filter(|&p| owners[p] == i).collect())
            .collect();
        assert_eq!(combine_primaries(&reports).unwrap(), *owners);
        let mut bad = reports.clone();
        bad[1].push(0);
        assert!(combine_primaries(&bad)
            .unwrap_err()
            .contains("multiple primaries"));
        bad[1].pop();
        bad[0].pop();
        assert!(combine_primaries(&bad).unwrap_err().contains("no primary"));
        bad[0].push(PARTITIONS);
        assert!(combine_primaries(&bad).unwrap_err().contains("outside"));
        assert!(discover("unused", 2, 0).unwrap_err().contains("missing"));
        let mut groups = bulk_groups(&(0..PARTITIONS).collect::<Vec<_>>(), owners, 1000).unwrap();
        let original = groups[0].clone();
        groups[0][1] = groups[0][0];
        assert!(validate_bulk(&groups, owners, 1000)
            .unwrap_err()
            .contains("repeats"));
        groups[0] = original.clone();
        groups[0][0] = reports[(owners[original[0]] + 1) % 3][0];
        assert!(validate_bulk(&groups, owners, 1000)
            .unwrap_err()
            .contains("crosses"));
        groups[0] = original.clone();
        groups[0].pop();
        assert!(validate_bulk(&groups, owners, 1000)
            .unwrap_err()
            .contains("width"));
        groups[0] = original;
        let outside_group = reports[owners[groups[0][0]]]
            .iter()
            .copied()
            .find(|p| !groups[0].contains(p))
            .unwrap();
        let plan_counts = |p| groups.iter().flatten().filter(|&&q| q == p).count();
        let groups_quota = 1000 * WIDTH / PARTITIONS;
        // Every group is structurally valid but repeating one group
        // eventually violates the global quota.
        assert!((groups_quota..=groups_quota + 1).contains(&plan_counts(outside_group)));
        let repeated = groups[0].clone();
        groups.fill(repeated);
        assert!(validate_bulk(&groups, owners, 1000)
            .unwrap_err()
            .contains("quota"));
        assert!(bulk_groups(
            &(0..PARTITIONS).collect::<Vec<_>>(),
            &model([7, 133, 131]).primary,
            100
        )
        .is_err());
        assert!(CellPlan::build(&p, ("read", "owner", 128), "audit", 1, SLOT_LIMIT + 1).is_err());
    }
}
