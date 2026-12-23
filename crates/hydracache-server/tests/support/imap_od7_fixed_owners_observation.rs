use std::collections::BTreeMap;
use std::net::SocketAddr;

use serde::{Deserialize, Serialize};

use super::{schedule, Pair, Roster, PARTITIONS};
use crate::imap_od7_read_refusal::Leader;

#[derive(Debug, Deserialize, Eq, PartialEq)]
struct Overview {
    source: String,
    leader: Option<Leader>,
    members: Vec<Member>,
}

#[derive(Debug, Deserialize, Eq, PartialEq)]
struct Member {
    node_id: String,
    generation: u64,
    role: String,
    reachable: bool,
}

#[derive(Deserialize)]
struct Readiness {
    ready: bool,
    epoch: u64,
    reason: String,
}

#[derive(Deserialize)]
struct Page {
    schema_version: u32,
    readiness: Readiness,
    complete: bool,
    observation_epoch: u64,
    observation_sequence: u64,
    age_ms: u64,
    compatible_members: usize,
    reachable_members: usize,
    partitions: Vec<Row>,
    next_after: Option<usize>,
}

#[derive(Deserialize)]
struct Row {
    id: usize,
    local_primary: bool,
    local_backup: bool,
}

#[derive(Clone, Debug, Serialize)]
pub(super) struct Observation {
    pub(super) placement: schedule::Placement,
    pub(super) owners: Vec<Pair>,
    pub(super) leader_slot: usize,
    pub(super) pages: Vec<Pages>,
}

#[derive(Clone, Debug, Serialize)]
pub(super) struct Pages {
    pub(super) sequence: u64,
    page_ages_ms: Vec<u64>,
    conflicts: usize,
    primary: Vec<usize>,
    backup: Vec<usize>,
}

pub(super) async fn observe(
    http: &reqwest::Client,
    roster: &Roster,
) -> Result<Observation, String> {
    let addresses = roster.addresses();
    let observations =
        futures_util::future::try_join_all(addresses[6..9].iter().map(|&address| async move {
            observe_node(http, address)
                .await
                .map_err(|error| format!("admin {address}: {error}"))
        }))
        .await?;
    let (overview, _) = &observations[0];
    if observations.iter().any(|(view, _)| view != overview) {
        let leaders = observations
            .iter()
            .map(|(view, _)| &view.leader)
            .collect::<Vec<_>>();
        return Err(format!("members disagree on authority: {leaders:?}"));
    }
    if overview.members.len() != 3
        || overview
            .members
            .iter()
            .any(|member| member.generation == 0 || !member.reachable || member.role != "member")
    {
        return Err("invalid member generation, role or reachability".into());
    }
    let roster_members: BTreeMap<_, _> = overview
        .members
        .iter()
        .map(|member| (member.node_id.as_str(), member.generation))
        .collect();
    let members = roster
        .identities
        .iter()
        .map(|id| {
            let generation = roster_members
                .get(id.as_str())
                .ok_or("missing registered identity")?;
            Ok(schedule::Member {
                node_id: id.clone(),
                generation: *generation,
            })
        })
        .collect::<Result<Vec<_>, String>>()?;
    let leader = overview.leader.clone().ok_or("missing leader")?;
    let leader_slot = roster.slot(&leader.node_id)?;
    let pages = observations
        .into_iter()
        .map(|(_, pages)| pages)
        .collect::<Vec<_>>();
    let owners = (0..PARTITIONS)
        .map(|id| {
            let primary = exactly_one(&pages, id, "primary", |page| &page.primary)?;
            let backup = exactly_one(&pages, id, "backup", |page| &page.backup)?;
            if primary == backup {
                return Err(format!("partition {id} has the same primary and backup"));
            }
            Ok(Pair { primary, backup })
        })
        .collect::<Result<Vec<_>, String>>()?;
    let primary = owners.iter().map(|pair| pair.primary).collect();
    Ok(Observation {
        placement: schedule::Placement {
            members,
            leader,
            primary,
        },
        owners,
        leader_slot,
        pages,
    })
}

fn exactly_one(
    pages: &[Pages],
    id: usize,
    role: &str,
    ids: impl Fn(&Pages) -> &[usize],
) -> Result<usize, String> {
    let mut slots = pages
        .iter()
        .enumerate()
        .filter_map(|(slot, page)| ids(page).binary_search(&id).is_ok().then_some(slot));
    match (slots.next(), slots.next()) {
        (Some(slot), None) => Ok(slot),
        _ => Err(format!(
            "partition {id} needs exactly one {role} across all three views"
        )),
    }
}

async fn overview(http: &reqwest::Client, address: SocketAddr) -> Result<Overview, String> {
    let mut view = http
        .get(format!(
            "http://{address}{}",
            crate::ADMIN_CLUSTER_OVERVIEW_PATH
        ))
        .send()
        .await
        .map_err(|error| error.to_string())?
        .error_for_status()
        .map_err(|error| error.to_string())?
        .json::<Overview>()
        .await
        .map_err(|error| error.to_string())?;
    view.members
        .sort_by(|left, right| left.node_id.cmp(&right.node_id));
    if view.source != "live"
        || view
            .leader
            .as_ref()
            .is_none_or(|leader| leader.epoch == 0 || leader.term == 0)
    {
        return Err(format!("expected live authority, got {:?}", view.leader));
    }
    Ok(view)
}

async fn observe_node(
    http: &reqwest::Client,
    address: SocketAddr,
) -> Result<(Overview, Pages), String> {
    let before = overview(http, address).await?;
    let epoch = before
        .leader
        .as_ref()
        .expect("validated live overview")
        .epoch;
    let pages = read_pages(http, address, epoch).await?;
    let after = overview(http, address).await?;
    if before != after {
        return Err(format!(
            "authority changed while paging: {:?} -> {:?}",
            before.leader, after.leader
        ));
    }
    Ok((after, pages))
}

fn check_page(page: &Page, epoch: u64, sequence: Option<u64>) -> Result<(), String> {
    if page.schema_version != 1
        || !page.complete
        || page.observation_sequence == 0
        || page.age_ms > 3000
        || !page.readiness.ready
        || page.readiness.reason != "ready"
        || page.readiness.epoch != epoch
        || page.observation_epoch != epoch
        || page.compatible_members != 3
        || page.reachable_members != 3
        || sequence.is_some_and(|seq| seq != page.observation_sequence)
    {
        return Err(format!("stale or incomplete owner page (epoch {epoch}, page epoch {}, sequence {}, age {} ms, readiness {})",
            page.observation_epoch, page.observation_sequence, page.age_ms, page.readiness.reason));
    }
    Ok(())
}

async fn read_pages(
    http: &reqwest::Client,
    address: SocketAddr,
    epoch: u64,
) -> Result<Pages, String> {
    let base = format!("http://{address}{}?limit=64", crate::MANAGEMENT_IMAP_PATH);
    // A concurrent publication invalidates the cursor. Only retry complete
    // pages within the same bracketed view of authority.
    for conflicts in 0..8 {
        let mut sequence = None;
        let mut primary = Vec::new();
        let mut backup = Vec::new();
        let mut page_ages_ms = Vec::new();
        let mut expected = 0;
        loop {
            let url = match sequence {
                Some(sequence) => format!("{base}&after={}&sequence={sequence}", expected - 1),
                None => base.clone(),
            };
            let response = crate::w10h_admin(http.get(url))
                .send()
                .await
                .map_err(|err| err.to_string())?;
            if response.status() == reqwest::StatusCode::CONFLICT {
                break;
            }
            let page: Page = response
                .error_for_status()
                .map_err(|err| err.to_string())?
                .json()
                .await
                .map_err(|err| err.to_string())?;
            check_page(&page, epoch, sequence)?;
            sequence = Some(page.observation_sequence);
            page_ages_ms.push(page.age_ms);
            if page.partitions.is_empty() || page.partitions.len() > 64 {
                return Err("invalid owner page size".into());
            }
            for row in page.partitions {
                if row.id != expected
                    || row.id >= PARTITIONS
                    || (row.local_primary && row.local_backup)
                {
                    return Err(format!(
                        "invalid, ambiguous or noncontiguous owner row {}",
                        row.id
                    ));
                }
                if row.local_primary {
                    primary.push(row.id);
                }
                if row.local_backup {
                    backup.push(row.id);
                }
                expected += 1;
            }
            match page.next_after {
                Some(last) if expected < PARTITIONS && last == expected - 1 => continue,
                None if expected == PARTITIONS => {
                    return Ok(Pages {
                        sequence: page.observation_sequence,
                        page_ages_ms,
                        conflicts,
                        primary,
                        backup,
                    })
                }
                _ => return Err("invalid owner page cursor or missing partition".into()),
            }
        }
    }
    Err("owner page publication changed during eight pagination attempts".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn od7_fixed_owners_rejects_stale_management_page() {
        let mut page: Page = serde_json::from_value(serde_json::json!({
            "schema_version":1,"readiness":{"ready":true,"epoch":9,"reason":"ready"},
            "complete":true,"observation_epoch":9,"observation_sequence":7,"age_ms":5,
            "compatible_members":3,"reachable_members":3,"partitions":[],"next_after":null
        }))
        .unwrap();
        check_page(&page, 9, Some(7)).unwrap();
        assert!(check_page(&page, 10, Some(7)).is_err());
        assert!(check_page(&page, 9, Some(8)).is_err());
        page.age_ms = 3001;
        assert!(check_page(&page, 9, Some(7)).is_err());
    }
}
