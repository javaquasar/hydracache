//! Native C1 test in an isolated S2 fixture. No daemons, sockets or live GETs.
use super::*;
use super::super::measurement::{Phase, run_phase_at};
use std::io::{BufWriter, Write};
use std::sync::atomic::AtomicU64;

const MAP: &str = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77";
const RESERVE: u64 = 64 * 1024 * 1024;
const MODEL: &str = "local181-c1-native/v1";

fn configuration(stage: Stage, variant: Variant, order: &str, size: Option<usize>) -> Config {
    let short = stage == Stage::Calibration;
    let arm = json!({"generator":"c1","marked":false});
    serde_json::from_value(json!({
        "schema_version": 2, "quickack_variant": variant, "payload_bytes": size,
        "observation_sensors":"off","kind":"owner_get","stage":stage,"arm_a":arm,"arm_b":arm,
        "order":order,"operations_per_block":if short { SHORT_COUNT } else { REPEAT_C1_COUNT },
        "warmup_operations":if short { schedule::PARTITIONS } else { SHORT_COUNT },
        "evidence_dir":"/unused-181/evidence","private_root":"/unused-181/private",
        "network":{"kind":"private_netns","namespace_inode":2,"host_namespace_inode":1,
                   "netem_hook":"/unused-181/netem"},
        "control":{"pacer_cpu":cpu::PACER_CPU,"stop_file":"/unused-181/stop",
                   "placement_request":"/unused-181/request","placement_ready":"/unused-181/ready",
                   "placement_post_request":"/unused-181/after-request",
                   "placement_post_ready":"/unused-181/after-ready"}
    })).unwrap()
}

fn archive() -> (schedule::Placement, fixed_owners::Roster) {
    #[derive(Deserialize)]
    struct Archived {
        members: Vec<schedule::Member>,
        leader: crate::imap_od7_read_refusal::Leader,
        primary: Vec<usize>,
    }
    let source: Value = serde_json::from_slice(include_bytes!("c1_inputs.json")).unwrap();
    let captured: Archived = serde_json::from_value(source["placement"].clone()).unwrap();
    let placement = schedule::Placement {
        members: captured.members, leader: captured.leader, primary: captured.primary,
    };
    let roster = serde_json::from_value(source["roster"].clone()).unwrap();
    (placement, roster)
}

fn output() -> PathBuf {
    let path = PathBuf::from(std::env::var_os("OD7_EXPORT_181").unwrap());
    assert!(path.is_absolute() && path.is_dir());
    path
}

fn hashes() -> (String, String) {
    (std::env::var("OD7_EXE_SHA_181").unwrap(), std::env::var("OD7_BUILD_SHA_181").unwrap())
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
struct Edge {
    generations: [u32; 3],
    counts: [u64; 3],
    clock_ns: u64,
    free: u64,
}

fn verify_edges(previous: &Edge, before: &Edge, after: &Edge, added: [u64; 3])
    -> Result<(), &'static str>
{
    if previous.generations != before.generations || before.generations != after.generations {
        return Err("generation_discontinuity");
    }
    if previous.counts != before.counts ||
        (0..3).any(|i| before.counts[i].checked_add(added[i]) != Some(after.counts[i]))
    {
        return Err("counter_discontinuity");
    }
    if previous.clock_ns != before.clock_ns || after.clock_ns < before.clock_ns {
        return Err("clock_discontinuity");
    }
    if before.free < RESERVE || after.free < RESERVE {
        return Err("reserve");
    }
    Ok(())
}

#[derive(Default)]
struct Gate { cal: usize, aa: [usize; 2] }

impl Gate {
    fn admit(&self, stage: Stage) -> bool {
        match stage {
            Stage::Calibration => self.cal < 2,
            Stage::Aa => self.cal == 2,
            Stage::PolicyComparison => self.cal == 2 && self.aa == [4, 4],
            _ => false,
        }
    }

    fn finish(&mut self, stage: Stage, policy: Variant, phases: usize, passes: bool)
        -> Result<(), &'static str>
    {
        let wanted = match stage {
            Stage::Calibration => 8,
            Stage::Aa | Stage::PolicyComparison => 16,
            _ => return Err("stage"),
        };
        if phases != wanted { return Err("missing_phase"); }
        if !passes { return Err("repeatability"); }
        match stage {
            Stage::Calibration => self.cal += 1,
            Stage::Aa => self.aa[usize::from(policy == Variant::E)] += 1,
            _ => {}
        }
        Ok(())
    }
}

#[derive(Default)]
struct Progress { completed: usize, failed: bool }

impl Progress {
    async fn dispatch(
        &mut self, plan: &schedule::CellPlan<'_>, counts: Arc<[AtomicU64; 3]>,
        latency: u64, refuse: Option<usize>,
    ) -> Result<Phase, &'static str> {
        if self.failed { return Err("previous_phase_failed"); }
        let sdk = planned::OfflineSdk181::new(plan, counts, latency, refuse);
        let run = planned::Run::with_offline_sdk181(plan, sdk);
        let phase = run_phase_at(plan.slots.len(), Mode::Closed, 1, Instant::now(), None,
            move |row, start| {
                let run = run.clone();
                async move { run.operation(row, start).await }
            }).await;
        self.failed = phase.first_failure_id.is_some() || phase.attempts.len() != phase.planned;
        self.completed += usize::from(!self.failed);
        Ok(phase)
    }
}

fn read_counts(counts: &[AtomicU64; 3]) -> [u64; 3] {
    std::array::from_fn(|i| counts[i].load(std::sync::atomic::Ordering::Relaxed))
}

fn hex_digest(text: &str) -> [u8; 32] {
    assert_eq!(text.len(), 64);
    std::array::from_fn(|i| u8::from_str_radix(&text[i * 2..i * 2 + 2], 16).unwrap())
}

fn binary_row(
    writer: &mut impl Write, slot: &schedule::Slot, row: &Attempt, begin: &Edge,
) -> std::io::Result<()> {
    let sdk = row.primary.start_ns.unwrap();
    let reply = row.primary.reply_ns.unwrap();
    let done = row.done_ns.unwrap();
    let confirmed = row.sample().is_some();
    assert_eq!(row.owner_slot, Some(slot.owner));
    assert_eq!(row.endpoint_slot, Some(slot.endpoint));
    writer.write_all(&u32::try_from(row.id).unwrap().to_le_bytes())?;
    writer.write_all(&u16::try_from(slot.partitions[0]).unwrap().to_le_bytes())?;
    writer.write_all(&u16::try_from(slot.use_index).unwrap().to_le_bytes())?;
    writer.write_all(&[slot.owner.try_into().unwrap(), slot.endpoint.try_into().unwrap()])?;
    writer.write_all(&begin.generations[slot.owner].to_le_bytes())?;
    writer.write_all(&[if confirmed { 1 } else { 2 }])?;
    for tick in [row.scheduled_ns, sdk, reply, done] {
        writer.write_all(&(begin.clock_ns + tick).to_le_bytes())?;
    }
    let length = u16::try_from(row.local181_value_bytes.unwrap_or(0)).unwrap();
    writer.write_all(&length.to_le_bytes())?;
    let hash = row.observed_value_sha256.as_deref().map(hex_digest).unwrap_or_default();
    writer.write_all(&hash)
}

type Samples = [[Vec<u64>; 6]; 2];

fn collect(groups: &mut [Vec<u64>; 6], row: &Attempt) {
    let scheduled = row.sample().unwrap();
    let sdk = row.primary.reply_ns.unwrap() - row.primary.start_ns.unwrap();
    for (index, time) in [scheduled, sdk].into_iter().enumerate() {
        groups[index].push(time);
        match row.owner_slot {
            Some(0) => groups[2 + index].push(time),
            Some(1) => groups[4 + index].push(time),
            _ => {}
        }
    }
}

fn p99(rows: &mut [u64]) -> u64 {
    let rank = (rows.len() * 99).div_ceil(100);
    *rows.select_nth_unstable(rank - 1).1
}

#[tokio::test(start_paused = true)]
#[ignore = "offline native C1 export only"]
async fn local181_full() {
    let output = output();
    let (binary_sha, build_sha) = hashes();
    let (placement, roster) = archive();
    let mut gate = Gate::default();
    let mut index = 0;
    let mut ordinal = 0;
    let mut counts_total = [0, 0];
    let mut bundles = Vec::new();
    for (stage, cycle, order, choices, stage_name) in [
        (Stage::Calibration,1,"ABBA","BE","cal"),
        (Stage::Aa,1,"ABBABAAB","BE","aa"),
        (Stage::Aa,2,"BAABABBA","EB","aa"),
        (Stage::Aa,3,"BAABABBA","EB","aa"),
        (Stage::Aa,4,"ABBABAAB","BE","aa"),
        (Stage::PolicyComparison,1,"ABBABAAB","BE","pair"),
        (Stage::PolicyComparison,2,"BAABABBA","EB","pair"),
    ] {
        for label in choices.chars() {
            let variant = if label == 'B' { Variant::B } else { Variant::E };
            assert!(gate.admit(stage));
            let config = configuration(stage, variant, order, Some(4096));
            config.validate_plan(variant).unwrap();
            let blocks = config.fixed_blocks();
            let position = format!("draft179-c1-4096-{stage_name}-{cycle}-{label}");
            let mut timings: Samples = std::array::from_fn(|_| std::array::from_fn(|_| Vec::new()));
            let mut edge = Edge { generations: std::array::from_fn(|s| 100 + ordinal * 3 + s as u32),
                                  counts:[0;3], clock_ns:0, free:RESERVE };
            let counter = Arc::new(std::array::from_fn(|_| AtomicU64::new(0)));
            let mut progress = Progress::default();
            for block in &blocks {
                let plan = block.build(&placement).unwrap();
                let frozen = fixed_owners::plan_contract(block, &roster, &plan).unwrap();
                let mode = (block.dispatch["mode"].as_str(), block.dispatch["limit"].as_u64());
                assert_eq!(mode,(Some("closed"),Some(1)));
                assert_eq!(plan.payload_bytes,config.payload_bytes());
                let before = Edge { counts: read_counts(&counter), ..edge.clone() };
                let phase = progress.dispatch(
                    &plan, counter.clone(), if label=='B' {900_000} else {720_000}, None,
                ).await.unwrap();
                assert_eq!(phase.attempts.len(), block.count);
                assert_eq!(phase.peak_active,1);
                assert!(phase.first_failure_id.is_none());
                let mut add = [0u64;3];
                let mut clock = 0;
                let file = format!("phase-{index:03}.bin");
                let mut stream = BufWriter::new(fs::File::create(output.join(&file)).unwrap());
                for (id, (slot, row)) in plan.slots.iter().zip(&phase.attempts).enumerate() {
                    assert_eq!(row.id, id as u64);
                    assert_eq!(row.scheduled_ns, clock);
                    assert_eq!(row.local181_value_bytes, Some(4096));
                    clock = row.done_ns.unwrap();
                    add[slot.endpoint] += 1;
                    if !block.prefix {
                        let arm = usize::from(block.dispatch["label"] == "B");
                        collect(&mut timings[arm], row);
                    }
                    binary_row(&mut stream, slot, row, &before).unwrap();
                }
                stream.flush().unwrap();
                let after = Edge { counts:read_counts(&counter), clock_ns:before.clock_ns+clock,
                                   ..before.clone() };
                verify_edges(&edge, &before, &after, add).unwrap();
                write_json(&output.join(format!("phase-{index:03}.json")), &json!({
                    "schema":MODEL,"exe":binary_sha,"build":build_sha,
                    "position":position,"ordinal":ordinal,"index":index,"policy":label,
                    "part":block.name,"label":block.dispatch["label"],"count":block.count,
                    "plan":plan.digest(),"contract":frozen,"map":MAP,"leader":2,
                    "value_sha256":crate::sha256_hex(&planned::payload(SEED,plan.payload_bytes,0)),
                    "payload_bytes":plan.payload_bytes,"sdk":"offline_get","mode":"closed","limit":1,
                    "sensors":"off","marked":false,"file":file,"before":before,"after":after,
                    "observed":phase.attempts.len(),"failure":phase.first_failure_id
                })).unwrap();
                counts_total[usize::from(!block.prefix)] += phase.attempts.len();
                index += 1;
                edge = after;
            }
            let ranks: Vec<Vec<u64>> = if stage == Stage::Calibration { Vec::new() } else {
                timings.iter_mut().map(|arm|arm.iter_mut().map(|rows|p99(rows)).collect()).collect()
            };
            let passes = stage != Stage::Aa || ranks[0].iter().zip(&ranks[1])
                .all(|(&a,&b)| a > 0 && 20 * a.abs_diff(b) <= a);
            gate.finish(stage,variant,progress.completed,passes).unwrap();
            bundles.push(json!({"position":position,"stage":stage_name,"ranks":ranks}));
            ordinal += 1;
            println!("C1 position {ordinal} complete");
        }
    }
    assert_eq!((ordinal,index,counts_total,gate.aa),(14,208,[100472,1581056],[4,4]));
    write_json(&output.join("native.json"), &json!({
        "schema":MODEL,"test_executable_sha256":binary_sha,"build_sha256":build_sha,
        "positions":bundles,"phases":index,"blocks":104,"warmup_rows":counts_total[0],
        "measurement_rows":counts_total[1],"aa_pairs":gate.aa,"issued_gets":0,
        "execution_authorized":false,"qualification":false,
    })).unwrap();
}

#[tokio::test(start_paused = true)]
async fn local181_legacy128() {
    let (placement, _) = archive();
    let config = configuration(Stage::Calibration,Variant::B,"ABBA",None);
    config.validate_plan(Variant::B).unwrap();
    let blocks = config.fixed_blocks();
    assert!(blocks[0].dispatch.get("payload_bytes").is_none());
    let plan = blocks[0].build(&placement).unwrap();
    assert_eq!(plan.payload_bytes,128);
    let phase = Progress::default().dispatch(
        &plan,Arc::new(std::array::from_fn(|_| AtomicU64::new(0))),700_000,None,
    ).await.unwrap();
    assert_eq!(phase.samples().unwrap().len(),271);
    let value = crate::sha256_hex(&planned::payload(SEED,128,0));
    assert!(phase.attempts.iter().all(|row|row.local181_value_bytes==Some(128)
        && row.observed_value_sha256.as_ref()==Some(&value)));
    write_json(&output().join("legacy128.json"), &json!({
        "size":128,"rows":phase.attempts.len(),"native_plan_sha256":plan.digest(),
        "value_sha256":value,"issued_gets":0
    })).unwrap();
}

#[tokio::test(start_paused = true)]
async fn local181_refusals() {
    let (placement, _) = archive();
    let record = configuration(Stage::Calibration,Variant::B,"ABBA",Some(4096));
    let blocks = record.fixed_blocks();
    let plan = blocks[0].build(&placement).unwrap();
    let counts = Arc::new(std::array::from_fn(|_| AtomicU64::new(0)));
    let mut progress = Progress::default();
    let phase = progress.dispatch(&plan,counts.clone(),900_000,Some(7)).await.unwrap();
    assert_eq!(phase.first_failure_id,Some(7));
    assert_eq!(phase.attempts.len(),8);
    let origin = Edge { generations:[100,101,102], counts:[0;3], clock_ns:0, free:RESERVE };
    let mut primary = BufWriter::new(fs::File::create(output().join("refusal.bin")).unwrap());
    for (slot,row) in plan.slots.iter().zip(&phase.attempts) {
        binary_row(&mut primary,slot,row,&origin).unwrap();
    }
    primary.flush().unwrap();
    let before_measure = read_counts(&counts);
    let measurement = blocks[1].build(&placement).unwrap();
    let transition = progress.dispatch(&measurement,counts.clone(),900_000,None).await.unwrap_err();
    let after_measure = read_counts(&counts);
    let issued: u64 = after_measure.iter().zip(before_measure).map(|(b,a)| b-a).sum();
    assert_eq!((transition,issued),("previous_phase_failed",0));

    let mut truncated = Progress::default();
    let truncated_counts = Arc::new(std::array::from_fn(|_| AtomicU64::new(0)));
    for block in &blocks[..blocks.len()-1] {
        let plan = block.build(&placement).unwrap();
        let phase = truncated.dispatch(&plan,truncated_counts.clone(),900_000,None).await.unwrap();
        assert!(phase.first_failure_id.is_none());
    }
    let mut gate = Gate::default();
    let missing = gate.finish(Stage::Calibration,Variant::B,truncated.completed,true).unwrap_err();
    assert!(!gate.admit(Stage::Aa));
    gate.finish(Stage::Calibration,Variant::B,8,true).unwrap();
    gate.finish(Stage::Calibration,Variant::E,8,true).unwrap();
    for _ in 0..4 { gate.finish(Stage::Aa,Variant::B,16,true).unwrap(); }
    for _ in 0..3 { gate.finish(Stage::Aa,Variant::E,16,true).unwrap(); }
    assert!(!gate.admit(Stage::PolicyComparison));
    let before = Edge { generations:[100,101,102], counts:[1,2,3], clock_ns:100, free:RESERVE };
    let end = Edge { counts:[2,2,3], clock_ns:200,..before.clone() };
    assert!(verify_edges(&before,&before,&end,[1,0,0]).is_ok());
    let late = Edge { free:RESERVE-1,..end.clone() };
    let reserve = verify_edges(&before,&before,&late,[1,0,0]).unwrap_err();
    let reset = Edge { counts:[0,0,0],..before.clone() };
    let wrong = Edge { generations:[100,200,102],..before.clone() };
    let counter = verify_edges(&before,&reset,&end,[1,0,0]).unwrap_err();
    let generation = verify_edges(&before,&wrong,&end,[1,0,0]).unwrap_err();
    assert!(configuration(Stage::Aa,Variant::B,"ABBABAAB",Some(128)).validate_plan(Variant::B).is_err());
    let mut traced = configuration(Stage::Aa,Variant::B,"ABBABAAB",Some(4096));
    traced.arm_b.marked = true;
    assert!(traced.validate_plan(Variant::B).is_err());
    write_json(&output().join("refusals.json"), &json!({
        "missing_last_calibration_phase":missing,"reserve_at_end":reserve,
        "truncated_calibration_phases":truncated.completed,
        "generation_between_phases":generation,"counter_between_phases":counter,
        "technical_before_measurement":{"first_failure":phase.first_failure_id,
            "attempts":phase.attempts.len(),"warmup_plan":phase.planned,
            "measurement_attempted":true,"measurement_issued":issued,"measurement_stop":transition,
            "sdk_counts":before_measure,"sdk_counts_after_attempted_transition":after_measure},
        "effect_after_incomplete_aa":gate.admit(Stage::PolicyComparison),
        "aa":[4,3],"issued_gets":0
    })).unwrap();
}
