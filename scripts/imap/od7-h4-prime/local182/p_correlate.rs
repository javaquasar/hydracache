fn correlate_server(phase: &Value, marks: &Value) -> bool {
    use std::collections::{BTreeMap, BTreeSet};

    let (Some(events), Some(identities), Some(attempts)) = (
        marks["rows"].as_array(), phase["transport"]["rows"].as_array(),
        phase["phase"]["attempts"].as_array(),
    ) else { return false };
    if identities.is_empty() || identities.len() != attempts.len() { return false; }
    let mut chains = BTreeMap::<_, [Option<u64>; 5]>::new();
    let mut contexts = BTreeMap::new();
    let mut proofs = BTreeMap::new();
    let mut reads = BTreeMap::new();
    for row in events {
        let (Some(slot), Some(context), Some(kind), Some(stamp)) = (
            row["slot"].as_u64().filter(|n| *n < 3), row["context"].as_str(),
            row["event"].as_str(), row["server_mono_ns"].as_u64(),
        ) else { return false };
        let fields = &row["fields"];
        match kind {
            "index_done" => { *proofs.entry((slot, context)).or_insert(0usize) += 1; }
            "owner_read" => {
                if reads.insert((slot, context), fields[0] == "true").is_some() { return false; }
            }
            _ => {}
        }
        let stage = match kind {
            "hc2_dispatch" => 0,
            "h2_get_read_index_context" => 1,
            "hc2_read_quorum" => 2,
            "hc2_dispatch_done" => 3,
            "hc2_reply_grpc_poll" => 4,
            _ => continue,
        };
        let (Some(generation), Some(correlation)) = (
            fields[0].as_str().and_then(|v| v.parse::<u64>().ok()),
            fields[1].as_str().and_then(|v| v.parse::<u64>().ok()),
        ) else { return false };
        let key = (slot, generation, correlation);
        let chain = chains.entry(key).or_default();
        if chain[stage].replace(stamp).is_some() { return false; }
        if stage == 1 {
            let Some(context) = fields[2].as_str() else { return false };
            contexts.insert(key, (slot, context));
        }
    }
    let mut ids = BTreeSet::new();
    for row in identities {
        let (Some(id), Some(generation), Some(correlation)) = (
            row["id"].as_u64().and_then(|n| usize::try_from(n).ok()),
            row["generation"].as_u64(), row["correlation"].as_u64(),
        ) else { return false };
        let Some(attempt) = attempts.get(id) else { return false };
        let Some(slot) = attempt["owner_slot"].as_u64().filter(|n| *n < 3) else { return false };
        if !ids.insert(id) || attempt["id"].as_u64() != Some(id as u64)
            || attempt["endpoint_slot"].as_u64() != Some(slot) || generation != 75001 + slot {
            return false;
        }
        let key = (slot, generation, correlation);
        let Some([Some(a), Some(b), Some(c), Some(d), Some(e)]) = chains.remove(&key) else { return false; };
        let Some(context) = contexts.remove(&key) else { return false };
        if !(a <= b && b <= c && c <= d && d <= e)
            || reads.remove(&context) != Some(true) || proofs.remove(&context) != Some(1) {
            return false;
        }
    }
    chains.is_empty() && contexts.is_empty() && reads.is_empty()
}
