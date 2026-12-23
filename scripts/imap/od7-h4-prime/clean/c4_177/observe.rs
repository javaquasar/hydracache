#[cfg(feature = "od7-read-trace")]
pub(super) async fn c4_observe(
    http: &reqwest::Client,
    roster: &Roster,
    archived: &Value,
    pinned: &schedule::Placement,
) -> Result<Value, String> {
    let observed = observation::observe(http, roster).await?;
    let reference = &archived["reference"];
    let owners: Vec<Pair> =
        serde_json::from_value(reference["owners"].clone()).map_err(|error| error.to_string())?;
    let map_sha256 = map_digest(roster, observed.leader_slot, &observed.owners);
    let same_pairs = owners.len() == PARTITIONS && observed.owners == owners;
    let same_placement = &observed.placement == pinned;
    let same_digest = reference["map_sha256"] == map_sha256;
    let leader_two_term_one = observed.leader_slot == 2 && observed.placement.leader.term == 1;
    Ok(json!({
        "observation": observed,
        "map_sha256": map_sha256,
        "same_pairs": same_pairs,
        "same_placement": same_placement,
        "same_digest": same_digest,
        "leader_two_term_one": leader_two_term_one,
        "passed": same_pairs && same_placement && same_digest && leader_two_term_one,
    }))
}
