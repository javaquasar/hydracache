"""Prepare the plain H4′ C4 test harness in a disposable source copy."""

import argparse
import hashlib
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
DEVELOPER = ROOT / "target/od7-pipeline-075/section-160/c4-developer"
SUPPORT = "crates/hydracache-server/tests/support"
RECEIPT = "h4-prime-c4-fixture-overlay.json"
OBSERVER_RECEIPT = "h4-prime-observer-overlay.json"


class FixtureOverlay:
    def __init__(self, source):
        self.source = source
        self.inputs = {}
        self.outputs = {}

    def edit(self, basename, old, new):
        name = f"{SUPPORT}/{basename}.rs"
        if name not in self.outputs:
            path = self.source / name
            if path.resolve(strict=True) != path:
                raise ValueError(f"fixture input uses a redirected path: {name}")
            self.inputs[name] = path.read_bytes()
            self.outputs[name] = self.inputs[name].decode("utf-8").replace("\r\n", "\n")
        data = self.outputs[name]
        if data.count(old) != 1:
            raise ValueError(f"expected exactly one C4 anchor in {name}: {old!r}")
        self.outputs[name] = data.replace(old, new)


def ax42_fixture(overlay):
    def edit(old, new):
        overlay.edit("imap_od7_ax42", old, new)

    edit("const PAYLOAD_BYTES: usize = 128;", """const PAYLOAD_BYTES: usize = 128;
const C4_LIMIT: usize = 4;
const C4_SOURCE: &str = "closed_replenishment";""")
    edit("    C1,\n    Tokio,\n    Linux,", "    C1,\n    C4,\n    Tokio,\n    Linux,")
    edit("    quickack_variant: Option<Variant>,\n    kind: Kind,",
         "    quickack_variant: Option<Variant>,\n    payload_bytes: Option<usize>,\n    kind: Kind,")
    edit("impl Config {\n    fn cpu_evidence", """impl Config {
    fn c4(&self) -> bool {
        self.arm_a.generator == Generator::C4 || self.arm_b.generator == Generator::C4
    }

    fn cpu_evidence""")
    edit('                    dispatch: json!({"kind":self.kind',
         '                    dispatch: {\n                        let mut dispatch = json!({"kind":self.kind')
    edit('''                        "mode":if arm.generator == Generator::C1 { "closed" } else { "paced" },
                        "limit":if arm.generator == Generator::C1 { 1 } else { PACED_LIMIT },
                        "rate":(arm.generator != Generator::C1).then_some(RATE),''',
         '''                        "mode":if matches!(arm.generator, Generator::C1 | Generator::C4) { "closed" } else { "paced" },
                        "limit":match arm.generator { Generator::C1 => 1, Generator::C4 => C4_LIMIT, _ => PACED_LIMIT },
                        "rate":(!matches!(arm.generator, Generator::C1 | Generator::C4)).then_some(RATE),''')
    edit('                        "namespace_isolated":self.network.isolated()}),',
         '''                        "namespace_isolated":self.network.isolated()});
                        if self.c4() {
                            dispatch["payload_bytes"] = json!(self.payload_bytes);
                            dispatch["load_source"] = json!(C4_SOURCE);
                        }
                        dispatch
                    },''')
    edit("        let short = self.stage == Stage::Calibration;", """        if self.c4() {
            if !self.cpu_evidence()
                || !matches!(selected, Variant::A | Variant::B | Variant::E)
                || !matches!(self.payload_bytes, Some(128 | 4096))
                || self.arm_a.generator != Generator::C4
                || self.arm_a != self.arm_b
                || self.arm_a.marked
                || !matches!(self.stage, Stage::Calibration | Stage::PolicyComparison)
                || (self.stage == Stage::Calibration && self.order != "ABBA")
            {
                return Err("unregistered continuous C4 owner GET workload".into());
            }
        } else if self.payload_bytes.is_some() {
            return Err("explicit payload_bytes requires C4".into());
        }
        let short = self.stage == Stage::Calibration;""")
    edit("matches!(self.arm_a.generator, Generator::C1 | Generator::Linux)",
         "matches!(self.arm_a.generator, Generator::C1 | Generator::C4 | Generator::Linux)")
    edit("        quickack_variant: Some(Variant::A),\n        kind: Kind::OwnerGet,",
         "        quickack_variant: Some(Variant::A),\n        payload_bytes: None,\n        kind: Kind::OwnerGet,")
    edit("fn registers_external_full_and_calibration_arms_for_all_policies() {",
         """fn c4_registers_both_sizes_and_refuses_unbound_or_mixed_workloads() {
    let temp = tempfile::tempdir().unwrap();
    let registration = temp.path().join("config.json");
    let arm = json!({"generator":"c4","marked":false});
    for (stage, order, count, warmup) in [
        ("calibration", "ABBA", SHORT_COUNT, schedule::PARTITIONS),
        ("policy_comparison", "ABBABAAB", FULL_COUNT, SHORT_COUNT),
        ("policy_comparison", "BAABABBA", FULL_COUNT, SHORT_COUNT),
    ] {
        let mut config = json!({
            "schema_version":2,"kind":"owner_get","stage":stage,"arm_a":arm,"arm_b":arm,
            "order":order,"operations_per_block":count,"warmup_operations":warmup,
            "evidence_dir":temp.path().join("evidence"), "private_root":temp.path().join("private"),
            "network":{"kind":"private_netns","namespace_inode":2,"host_namespace_inode":1,
                "netem_hook":temp.path().join("netem")},
            "control":{"pacer_cpu":4,"stop_file":temp.path().join("stop"),
                "placement_request":temp.path().join("before-request"),
                "placement_ready":temp.path().join("before-ready"),
                "placement_post_request":temp.path().join("after-request"),
                "placement_post_ready":temp.path().join("after-ready")}
        });
        for variant in [Variant::A, Variant::B, Variant::E] {
            config["quickack_variant"] = json!(variant);
            for size in [128, 4096] {
                config["payload_bytes"] = json!(size);
                fs::write(&registration, serde_json::to_vec(&config).unwrap()).unwrap();
                let blocks = fixed_registration(&registration, variant).unwrap();
                assert_eq!(blocks.len(), 2 * order.len());
                assert_eq!((blocks[0].count, blocks[1].count), (warmup, count));
                assert!(blocks.iter().all(|block| {
                    block.dispatch["payload_bytes"] == size
                        && block.dispatch["rate"].is_null()
                        && block.dispatch["limit"] == 4
                        && block.dispatch["load_source"] == C4_SOURCE
                }));
            }
        }
        for (field, invalid) in [
            ("payload_bytes", Value::Null),
            ("payload_bytes", json!(512)),
            ("arm_b", json!({"generator":"c1","marked":false})),
            ("arm_b", json!({"generator":"c4","marked":true})),
            ("quickack_variant", json!(Variant::C)),
        ] {
            let mut bad = config.clone();
            bad[field] = invalid;
            let selected = if field == "quickack_variant" { Variant::C } else { Variant::E };
            fs::write(&registration, serde_json::to_vec(&bad).unwrap()).unwrap();
            assert!(fixed_registration(&registration, selected).is_err());
        }
    }
}

#[test]
fn registers_external_full_and_calibration_arms_for_all_policies() {""")
    edit("        let (mode, limit, lead) = if arm.generator == Generator::C1 {",
         """        let replenish_closed = arm.generator == Generator::C4;
        let (mode, limit, lead) = if replenish_closed {
            (Mode::Closed, C4_LIMIT, Duration::ZERO)
        } else if arm.generator == Generator::C1 {""")
    edit("                clock,\n                timer: timer.as_mut(),",
         "                clock,\n                replenish_closed,\n                timer: timer.as_mut(),")
    edit("        let routes_good = plan.is_none_or(|plan| {",
         """        let refill_good = !replenish_closed || trace.continuously_refilled(&phase, C4_LIMIT);
        let routes_good = plan.is_none_or(|plan| {""")
    edit("                        && row.mutation_method.is_none()\n                        && row.observed_value_sha256",
         """                        && row.mutation_method.is_none()
                        && (!replenish_closed || row.observed_value_bytes == Some(plan.payload_bytes))
                        && row.observed_value_sha256""")
    edit("        let passed = complete && routes_good && observations_good && cpu_issue.is_none();",
         """        let passed = complete && refill_good && routes_good && observations_good && cpu_issue.is_none();""")
    edit("    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));",
         """    let payload_bytes = cfg.payload_bytes.unwrap_or(PAYLOAD_BYTES);
    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, payload_bytes, 0));""")
    edit('    let run = json!({\n', '    let mut run = json!({\n')
    edit('"payload_bytes":PAYLOAD_BYTES,"rate":RATE,', '"payload_bytes":payload_bytes,"rate":RATE,')
    edit("    let run = if let Some(stamp) = stamp.as_ref() {", """    if cfg.c4() {
        run["rate"] = Value::Null;
        run["paced_in_flight_limit"] = Value::Null;
        run["closed_in_flight_limit"] = json!(C4_LIMIT);
        run["load_source"] = json!(C4_SOURCE);
    }
    let run = if let Some(stamp) = stamp.as_ref() {""")
    edit('            ("read", "owner", PAYLOAD_BYTES),', '            ("read", "owner", payload_bytes),')
    edit('            let get = || plan.as_ref().zip(fixture.as_ref()).map(|(plan, fixture)| planned::Run::new(plan,&fixture.clients));',
         '''            let get = || plan.as_ref().zip(fixture.as_ref()).map(|(plan, fixture)|
                planned::Run::with_value_lengths(plan,&fixture.clients,cfg.c4()));''')


def owner_registration(overlay):
    def edit(old, new):
        overlay.edit("imap_od7_fixed_owners", old, new)

    edit("impl Block {\n    pub(super) fn build", """impl Block {
    fn registered_payload_bytes(&self) -> Result<Option<usize>, String> {
        match self.dispatch.get("payload_bytes") {
            None => Ok(None),
            Some(size) => match size.as_u64() {
                Some(128) => Ok(Some(128)),
                Some(4096) => Ok(Some(4096)),
                _ => Err("invalid registered C4 payload_bytes".into()),
            },
        }
    }

    fn payload_bytes(&self) -> Result<usize, String> {
        Ok(self.registered_payload_bytes()?.unwrap_or(128))
    }

    pub(super) fn build""")
    edit('            ("read", "owner", 128),', '            ("read", "owner", self.payload_bytes()?),')
    edit("        || plan.payload_bytes != 128", "        || plan.payload_bytes != block.payload_bytes()?")
    edit("struct Reference {\n    schema_version: u32,", """struct Reference {
    schema_version: u32,
    #[serde(skip_serializing_if = "Option::is_none")]
    payload_bytes: Option<usize>,""")
    edit("fn require_variant(reference: &Reference", """fn registered_payload_bytes(blocks: &[Block]) -> Result<Option<usize>, String> {
    let mut sizes = blocks.iter().map(Block::registered_payload_bytes);
    let size = sizes.next().transpose()?.flatten();
    for next in sizes {
        if next? != size {
            return Err("C4 payload_bytes changed across registered blocks".into());
        }
    }
    Ok(size)
}

fn require_variant(reference: &Reference""")
    edit("        &Reference {\n            schema_version: 2,",
         "        &Reference {\n            schema_version: 2,\n            payload_bytes: registered_payload_bytes(&blocks)?,")
    edit("        if reference.schema_version != 2\n",
         "        if reference.schema_version != 2\n            || reference.payload_bytes != registered_payload_bytes(blocks)?\n")


def owner_get(overlay):
    def edit(old, new):
        overlay.edit("imap_od7_planned", old, new)

    edit("    pub(super) fn new(plan: &CellPlan<'_>, clients: &[Hc2Client]) -> Arc<Self> {\n        Arc::new(Self {",
         """    pub(super) fn new(plan: &CellPlan<'_>, clients: &[Hc2Client]) -> Arc<Self> {
        Self::with_value_lengths(plan, clients, false)
    }

    pub(super) fn with_value_lengths(
        plan: &CellPlan<'_>, clients: &[Hc2Client], record_value_length: bool,
    ) -> Arc<Self> {
        Arc::new(Self {
            record_value_length,""")
    edit("pub(super) struct Run {\n    clients:", "pub(super) struct Run {\n    record_value_length: bool,\n    clients:")
    edit("                row.observed_value_sha256 = Some(crate::sha256_hex(&got.value));",
         """                if self.record_value_length {
                    row.observed_value_bytes = Some(got.value.len());
                }
                row.observed_value_sha256 = Some(crate::sha256_hex(&got.value));""")


def dispatch(overlay):
    def edit(old, new):
        overlay.edit("imap_od7_measurement", old, new)

    edit("    pub(super) observed_value_sha256: Option<String>,",
         """    pub(super) observed_value_sha256: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) observed_value_bytes: Option<usize>,""")
    edit("            observed_value_sha256: None,", "            observed_value_sha256: None,\n            observed_value_bytes: None,")
    edit("    fn sequence(&self) -> usize {", """    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    pub(super) fn continuously_refilled(&self, phase: &Phase, limit: usize) -> bool {
        let count = self.releases.len();
        if count < limit
            || count != phase.planned
            || count != phase.attempts.len()
            || count != self.reaps.len()
            || phase.peak_active != limit
            || self.active_at_window_end != limit
        {
            return false;
        }
        let mut active = std::collections::BTreeSet::new();
        for (next, (release, row)) in self.releases.iter().zip(&phase.attempts).enumerate() {
            let scheduled = if next < limit {
                if release.sequence != next {
                    return false;
                }
                Some(0)
            } else {
                let reap = &self.reaps[next - limit];
                if !active.remove(&reap.id)
                    || reap.sequence != 2 * next - limit
                    || release.sequence != reap.sequence + 1
                    || row.released_ns < reap.reaped_ns
                {
                    return false;
                }
                phase.attempts.get(reap.id as usize).and_then(|row| row.done_ns)
            };
            if release.id != next as u64
                || release.id != row.id
                || scheduled != Some(row.scheduled_ns)
                || !active.insert(release.id)
            {
                return false;
            }
        }
        for (index, reap) in self.reaps[count - limit..].iter().enumerate() {
            if reap.sequence != 2 * count - limit + index
                || reap.reaped_ns < self.window_end_ns
                || !active.remove(&reap.id)
            {
                return false;
            }
        }
        active.is_empty()
    }

    fn sequence(&self) -> usize {""")
    edit("pub(super) struct PairObservation<'a> {\n    pub clock: Clock,",
         "pub(super) struct PairObservation<'a> {\n    pub clock: Clock,\n    pub replenish_closed: bool,")
    edit("    let mut next = 0;\n    while next < planned as u64", """    let mut next = 0;
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    let replenish_closed = pair.as_ref().is_some_and(|pair| pair.replenish_closed);
    #[cfg(not(all(target_os = "linux", feature = "od7-read-trace")))]
    let replenish_closed = false;
    while next < planned as u64""")
    edit("        if let Some(result) = tasks.try_join_next_with_id() {",
         """        // A continuous closed window consumes only one completion per replacement.
        // Even a ready completion must wait until the initial fill or next release.
        let ready = if replenish_closed { None } else { tasks.try_join_next_with_id() };
        if let Some(result) = ready {""")
    edit("        let previous_done = (limit == 1)\n", "        let previous_done = (limit == 1 || replenish_closed)\n")
    edit("        let scheduled = if pair.is_some() && next == 0 && matches!(mode, Mode::Closed) {",
         """        let scheduled = if (replenish_closed && next < limit as u64)
            || (pair.is_some() && next == 0 && matches!(mode, Mode::Closed))
        {""")
    edit("    fn finish_noop(mut row: Attempt, start: Instant) -> Attempt {", """    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    #[tokio::test(start_paused = true)]
    async fn c4_refills_one_credit_before_reaping_another_completion() {
        use std::sync::atomic::AtomicBool;

        let count = 11;
        let mut trace = DispatchTrace::with_capacity(count);
        let mut stop_reason = None;
        let mut crossed_window_end = false;
        let phase = run_pair_phase(
            count,
            Mode::Closed,
            4,
            Completion::Noop,
            PairObservation {
                clock: Clock::capture(Duration::ZERO),
                replenish_closed: true,
                timer: None,
                stop: &AtomicBool::new(false),
                at_window_end: &mut || crossed_window_end = true,
                stop_reason: &mut stop_reason,
            },
            &mut trace,
            |row, start| async move {
                // Multiple replies can become ready on the same wake.
                tokio::time::sleep(Duration::from_millis(5)).await;
                finish_noop(row, start)
            },
        ).await;
        assert!(crossed_window_end);
        assert!(stop_reason.is_none());
        assert!(phase.first_failure_id.is_none());
        assert!(trace.continuously_refilled(&phase, 4));
        let release = &mut trace.releases[4];
        let reap = &mut trace.reaps[1];
        // A two-reap batch before its replacement must fail receipt validation.
        std::mem::swap(&mut release.sequence, &mut reap.sequence);
        assert!(!trace.continuously_refilled(&phase, 4));
    }

    fn finish_noop(mut row: Attempt, start: Instant) -> Attempt {""")


def prepare(source, *, apply=False):
    source = source.resolve(strict=True)
    if apply and (
        source == DEVELOPER or not source.is_relative_to(DEVELOPER)
        or (source / ".git").exists() or (source / ".git").is_symlink()
    ):
        raise ValueError(f"apply requires a disposable copy beneath {DEVELOPER}")
    receipt = source / RECEIPT
    if receipt.exists() or receipt.is_symlink():
        raise ValueError("the C4 fixture source must be fresh")
    observer_receipt = source / OBSERVER_RECEIPT
    if observer_receipt.exists() or observer_receipt.is_symlink():
        raise ValueError("C4 requires the plain source copy")
    overlay = FixtureOverlay(source)
    ax42_fixture(overlay)
    if b"HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR" in overlay.inputs[f"{SUPPORT}/imap_od7_ax42.rs"]:
        raise ValueError("C4 requires the plain source copy")
    owner_registration(overlay)
    owner_get(overlay)
    dispatch(overlay)
    outputs = {name: data.encode("utf-8") for name, data in overlay.outputs.items()}
    result = {
        "schema_version": 1,
        "overlay": "h4-prime-plain-c4-fixture",
        "input_sha256": {name: hashlib.sha256(data).hexdigest() for name, data in overlay.inputs.items()},
        "output_sha256": {name: hashlib.sha256(data).hexdigest() for name, data in outputs.items()},
    }
    if apply:
        for name, data in outputs.items():
            (source / name).write_bytes(data)
        with receipt.open("x", encoding="utf-8", newline="\n") as out:
            json.dump(result, out, sort_keys=True, indent=2)
            out.write("\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="modify a disposable copy beneath c4-developer")
    args = parser.parse_args()
    print(json.dumps(prepare(args.source, apply=args.apply), sort_keys=True, indent=2))
