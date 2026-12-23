//! Clean, untraced counterpart to the fixed-count OwnerGet path.
//! No launcher. The controller must attest the placement, SDK generation and
//! preload receipts before handing the borrowed clients to this adapter.
use super::schedule::{CellPlan, Operation, Placement, PARTITIONS, SLOT_LIMIT};
use crate::od7_phase217::{self as timed, Config, GetTarget, PhaseExport, Route, Stop};
use bytes::Bytes;
use hydracache_client_hc2::Hc2Client;

#[allow(dead_code)]
pub(crate) struct Prepared {
    targets: Vec<GetTarget>,
    digest: String,
    size: usize,
}

#[allow(dead_code)]
impl Prepared {
    /// Owner GET has no predecessors. CellPlan repeats exactly one complete
    /// partition permutation. Freeze its keys before preload, outside the clock.
    pub(super) fn build(
        placement: &Placement,
        size: usize,
        phase: &str,
        generations: [u64; 3],
    ) -> Result<Self, String> {
        if generations.contains(&0) || phase.is_empty() || !matches!(size, 128 | 4096) {
            return Err("invalid P1 generation, label or payload".into());
        }
        let plan = CellPlan::build(
            placement,
            ("read", "owner", size),
            phase,
            75_007,
            PARTITIONS,
        )?;
        Self::from_plan(&plan, generations)
    }

    fn from_plan(plan: &CellPlan<'_>, generations: [u64; 3]) -> Result<Self, String> {
        let size = plan.payload_bytes;
        let expected = super::planned::payload(plan.seed, size, 0);
        let mut targets = Vec::with_capacity(PARTITIONS);
        for slot in &plan.slots {
            if slot.operation != Operation::Get
                || slot.endpoint != slot.owner
                || !slot.predecessors.is_empty()
            {
                return Err("P1 requires independent owner reads".into());
            }
            targets.push(GetTarget {
                route: Route {
                    slot: slot.endpoint,
                    owner_slot: slot.owner,
                    connection_generation: generations[slot.endpoint],
                },
                key: Bytes::from(plan.keys[slot.partitions[0]][0].clone()),
                expected: expected.clone(),
            });
        }
        Ok(Self {
            targets,
            size,
            digest: plan.digest(),
        })
    }

    pub(crate) fn preload(&self) -> (&str, &[GetTarget]) {
        (&self.digest, &self.targets)
    }

    pub(crate) fn target(&self, id: u64) -> Option<GetTarget> {
        if id >= SLOT_LIMIT as u64 {
            return None;
        }
        let t = &self.targets[id as usize % PARTITIONS];
        Some(GetTarget {
            route: t.route,
            key: t.key.clone(),
            expected: t.expected.clone(),
        })
    }

    pub(super) async fn execute(
        &self,
        clients: [Hc2Client; 3],
        expected_plan: &str,
        config: Config,
        stop: Stop,
    ) -> Result<PhaseExport, &'static str> {
        if config.key.split('-').next() != Some(self.size.to_string().as_str())
            || self.digest != expected_plan
        {
            return Err("P1 preloaded plan changed");
        }
        let clock = timed::LinuxClock::new().map_err(|_| "P1 timer unavailable")?;
        timed::issue_phase(
            clock,
            config,
            stop,
            |id| self.target(id),
            move |_, route, key| {
                let client = clients[route.slot].clone();
                async move { timed::sdk_get(&client, key, None).await }
            },
        )
        .await
    }
}

#[cfg(test)]
pub(crate) struct RecordedCycle {
    pub(crate) replay: serde_json::Value,
    pub(crate) raw_plan: Vec<u8>,
}

#[cfg(test)]
pub(crate) fn recorded_owner_cycle(
    primary: Vec<usize>,
    size: usize,
    generations: [u64; 3],
) -> Result<(Prepared, RecordedCycle), String> {
    // Keep host identification out of the replay. Use the recorded primary
    // slots with the synthetic members from the existing CellPlan test model.
    let mut placement = super::schedule::model([91, 90, 90]);
    placement.primary = primary;
    let plan = CellPlan::build(
        &placement,
        ("read", "owner", size),
        "planned",
        75_007,
        PARTITIONS,
    )?;
    let prepared = Prepared::from_plan(&plan, generations)?;
    let cycle: Vec<_> = plan
        .slots
        .iter()
        .zip(prepared.preload().1)
        .map(|(slot, target)| {
            serde_json::json!({
                "partition": slot.partitions[0],
                "slot": target.route.slot,
                "generation": target.route.connection_generation,
                "key_sha256": crate::sha256_hex(&target.key),
                "value_sha256": crate::sha256_hex(&target.expected),
            })
        })
        .collect();
    let raw_plan = serde_json::to_vec(&plan).expect("serializable CellPlan");
    let replay = serde_json::json!({
        "plan_sha256": plan.digest(),
        "cycle": cycle,
        "cell_plan": plan,
    });
    Ok((prepared, RecordedCycle { replay, raw_plan }))
}

#[test]
fn od7_phase217_clean_plan_matches_owner_get_across_wrap() {
    let placement = super::schedule::model([91, 90, 90]);
    for size in [128, 4096] {
        let observed = Prepared::build(&placement, size, "planned", [11, 22, 33]).unwrap();
        let fixed = CellPlan::build(
            &placement,
            ("read", "owner", size),
            "planned",
            75_007,
            2 * PARTITIONS + 1,
        )
        .unwrap();
        assert_eq!(observed.preload().1.len(), PARTITIONS);
        for row in &fixed.slots {
            let t = observed.target(row.id as u64).unwrap();
            assert_eq!(row.endpoint, t.route.slot);
            assert_eq!(t.route.owner_slot, row.owner);
            assert_eq!(t.route.connection_generation, [11, 22, 33][row.owner]);
            assert_eq!(t.key.as_ref(), fixed.keys[row.partitions[0]][0].as_bytes());
            assert_eq!(t.expected, super::planned::payload(75_007, size, 0));
        }
        assert!(observed.target(SLOT_LIMIT as u64).is_none());
    }
    assert!(Prepared::build(&placement, 128, "planned", [11, 0, 33]).is_err());
}
