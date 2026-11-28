use super::*;
use hydracache::PartitionId;
use hydracache_client_hc2::{BatchItemOutcome, BatchItemState, BatchOperation, ClientError};
use std::ffi::OsStr;
use std::fs::File;
use std::io::{BufReader, BufWriter, Write};
use std::sync::Arc;

use hydracache_cluster_testkit::w10i_packaged_ledger as ledger;

const SDKS: [&str; 2] = ["rust", "java"];
const AUDIT_CHUNK: usize = 256;
const PREFILL_PARALLELISM: usize = 8;
const PREFILL_PROGRESS_TIMEOUT: Duration = Duration::from_secs(60);
// Both packaged clients used nine traffic partitions before the AX42 timeout.
pub(super) const PREFILL_TRAFFIC_PARTITIONS: usize = 9;

pub(super) struct PackageCommands<'a> {
    pub root: &'a Path,
    pub rust: &'a OsStr,
    pub java: &'a OsStr,
    pub classpath: &'a OsStr,
}

impl PackageCommands<'_> {
    fn spawn(
        &self,
        sdk: &str,
        action: &str,
        address: SocketAddr,
        label: &str,
        args: &[String],
    ) -> ChildGuard {
        let mut cmd = if sdk == "rust" {
            Command::new(self.rust)
        } else {
            let mut cmd = Command::new(self.java);
            cmd.args(["-XX:ActiveProcessorCount=2", "-cp"])
                .arg(self.classpath)
                .arg("io.hydracache.hazelcast.W10iPackagedLoadProbe");
            cmd
        };
        let path = self.root.join(format!("{sdk}-{label}.log"));
        let log = File::create(path).unwrap();
        ChildGuard(
            cmd.arg(action)
                .arg(self.root)
                .arg(address.to_string())
                .args(args)
                .stdout(Stdio::from(log.try_clone().unwrap()))
                .stderr(Stdio::from(log))
                .spawn()
                .unwrap(),
        )
    }

    pub(super) async fn watch(
        &self,
        cut: WatchCut<'_>,
        key: &Bytes,
        writer: &Hc2Client,
    ) -> WatchPair {
        let encoded = hex_digest(key);
        let children = std::array::from_fn(|index| {
            self.spawn(
                SDKS[index],
                "watch",
                cut.address,
                cut.label,
                &[
                    cut.label.to_owned(),
                    encoded.clone(),
                    cut.resume[index].to_string(),
                    cut.previous.to_owned(),
                    cut.label.to_owned(),
                    if cut.hold { "hold" } else { "close" }.into(),
                ],
            )
        });
        let mut pair = WatchPair {
            children,
            label: cut.label.to_string(),
            marks: [0; 2],
            held: cut.hold,
        };
        for (sdk, child) in SDKS.iter().zip(&mut pair.children) {
            await_java_marker(
                &mut child.0,
                self.root,
                &format!("{sdk}-{}.ready", cut.label),
            )
            .await;
        }
        let value = Bytes::copy_from_slice(cut.label.as_bytes());
        assert!(
            retry_w10i(|| writer.put(key.clone(), value.clone(), None, None))
                .await
                .applied
        );
        for (index, sdk) in SDKS.iter().enumerate() {
            let name = format!("{sdk}-{}.seen", cut.label);
            let child = &mut pair.children[index].0;
            await_java_marker(child, self.root, &name).await;
            pair.marks[index] = std::fs::read_to_string(self.root.join(name))
                .unwrap()
                .parse()
                .unwrap();
            assert!(pair.marks[index] > cut.resume[index]);
        }
        pair
    }
}

pub(super) struct WatchCut<'a> {
    pub label: &'a str,
    pub address: SocketAddr,
    pub resume: [u64; 2],
    pub previous: &'a str,
    pub hold: bool,
}

pub(super) struct WatchPair {
    children: [ChildGuard; 2],
    label: String,
    marks: [u64; 2],
    held: bool,
}

impl WatchPair {
    pub(super) async fn finish(mut self, tools: &PackageCommands<'_>) -> [u64; 2] {
        if self.held {
            assert!(self
                .children
                .iter_mut()
                .all(|child| child.0.try_wait().unwrap().is_none()));
            File::create(tools.root.join(format!("watch-{}.release", self.label))).unwrap();
        }
        for (sdk, child) in SDKS.iter().zip(&mut self.children) {
            let status = super::child_exit(&mut child.0).await;
            let log = std::fs::read_to_string(tools.root.join(format!("{sdk}-{}.log", self.label)))
                .unwrap();
            assert!(status.success(), "packaged {sdk} subscriber failed: {log}");
            print!("{log}");
        }
        self.marks
    }
}

pub(super) fn prepare_plans(
    root: &Path,
    cluster: &MemberCluster,
    reserved: &[PartitionId],
    duration: Duration,
    prefill: bool,
) -> WorkloadPlan {
    let rounds = ledger::planned_rounds(duration.as_secs()).expect("valid packaged duration");
    let scope = fixture_imap_scope();
    let members = placement_members(&cluster.spec.names);
    let mut eligible: Vec<_> = (0..D2_PARTITION_COUNT.get())
        .map(|id| {
            let place = RendezvousClusterOwnership
                .replicas_for_key(&format!("partition-{id}"), &members, 2)
                .unwrap();
            !reserved.contains(&PartitionId::new(id))
                && place.primary == members[1].node_id
                && place.backups == [members[2].node_id.clone()]
        })
        .collect();
    if prefill {
        for entry in eligible
            .iter_mut()
            .filter(|entry| **entry)
            .skip(PREFILL_TRAFFIC_PARTITIONS)
        {
            *entry = false;
        }
        assert_eq!(
            eligible.iter().filter(|&&entry| entry).count(),
            PREFILL_TRAFFIC_PARTITIONS,
            "prefill needs nine eligible traffic partitions"
        );
    }
    assert!(
        eligible.iter().any(|&eligible| eligible),
        "no partition for packaged load"
    );
    for sdk in SDKS {
        let mut plan =
            BufWriter::new(File::create_new(root.join(format!("{sdk}-load.plan"))).unwrap());
        let mut candidates = 0..;
        let mut key = || loop {
            let key = format!("w10i-load/{sdk}/{}", candidates.next().unwrap());
            let (partition, _) = scope.locate(key.as_bytes().to_vec()).unwrap();
            if eligible[partition.value() as usize] {
                break (hex_digest(key.as_bytes()), partition.value());
            }
        };
        for _ in 0..rounds {
            let [(a, pa), (b, pb)] = [key(), key()];
            writeln!(plan, "{a}\t{b}\t{pa}\t{pb}").unwrap();
        }
        plan.flush().unwrap();
    }
    WorkloadPlan {
        rounds,
        partitions: (0..D2_PARTITION_COUNT.get())
            .filter(|&id| eligible[id as usize])
            .map(PartitionId::new)
            .collect(),
    }
}

pub(super) struct WorkloadPlan {
    pub rounds: usize,
    partitions: Vec<PartitionId>,
}

impl WorkloadPlan {
    pub(super) async fn prefill(
        &self,
        client: &Hc2Client,
        control: (PartitionId, Bytes),
        target_version: u64,
    ) {
        let started = tokio::time::Instant::now();
        let slots = Arc::new(tokio::sync::Semaphore::new(PREFILL_PARALLELISM));
        let mut workers = tokio::task::JoinSet::new();
        println!(
            "W10i prefill started traffic_partitions={} traffic_version={target_version} control_partition={} control_version={}",
            self.partitions.len(),
            control.0.value(),
            target_version * 2,
        );
        for (partition, target, control_key) in self
            .partitions
            .iter()
            .map(|&partition| (partition, target_version, None))
            .chain([(control.0, target_version * 2, Some(control.1))])
        {
            let slots = slots.clone();
            let client = client.clone();
            workers.spawn(async move {
                let _slot = slots.acquire_owned().await.unwrap();
                prefill_partition(&client, partition, target, control_key).await;
            });
        }
        while let Some(result) = workers.join_next().await {
            result.unwrap();
        }
        println!(
            "W10i prefill completed elapsed_ms={}",
            started.elapsed().as_millis()
        );
    }
}

async fn prefill_partition(
    client: &Hc2Client,
    partition: PartitionId,
    target: u64,
    control_key: Option<Bytes>,
) {
    let scope = fixture_imap_scope();
    let mut candidates = 0..;
    let mut key = || loop {
        let key = format!(
            "w10i-prefill/{}/{}",
            partition.value(),
            candidates.next().unwrap()
        );
        let (located, _) = scope.locate(key.as_bytes().to_vec()).unwrap();
        if located == partition {
            break Bytes::from(key);
        }
    };
    let mut certified = 0;
    let mut next_progress = 4_096;
    let mut progress_at = tokio::time::Instant::now();
    let mut incomplete = 0;
    let request = RequestOptions::with_timeout(Duration::from_secs(2)).unwrap();
    while certified < target {
        let retained = control_key.clone().unwrap_or_else(&mut key);
        let seed = Bytes::from_static(b"seed");
        let mut batch = vec![
            BatchOperation::Put {
                key: retained.clone(),
                value: seed.clone(),
                ttl: None,
            },
            BatchOperation::CompareAndSet {
                key: retained.clone(),
                expected: seed.clone(),
                replacement: Bytes::from_static(b"updated"),
                ttl: None,
            },
        ];
        let removed = if control_key.is_some() {
            retained
        } else {
            let removed = key();
            batch.push(BatchOperation::Put {
                key: removed.clone(),
                value: seed,
                ttl: None,
            });
            removed
        };
        batch.push(BatchOperation::Delete { key: removed });
        let size = batch.len();
        let previous = certified;
        match client.batch_outcomes(batch, Some(request.clone())).await {
            Ok(outcomes) => {
                assert_eq!(outcomes.len(), size);
                for outcome in outcomes {
                    match prefill_version(outcome, partition).unwrap() {
                        Some(version) => {
                            assert!(version > certified, "prefill receipts are out of order");
                            certified = version;
                        }
                        None => incomplete += 1,
                    }
                }
            }
            Err(error) if prefill_transient(&error) => incomplete += size,
            Err(error) => panic!("prefill failed in partition {}: {error}", partition.value()),
        }
        if certified > previous {
            progress_at = tokio::time::Instant::now();
        } else {
            assert!(
                progress_at.elapsed() < PREFILL_PROGRESS_TIMEOUT,
                "prefill stopped making progress: partition={} version={certified} target={target} incomplete_items={incomplete}",
                partition.value()
            );
            tokio::time::sleep(Duration::from_millis(70)).await;
        }
        if certified >= next_progress && certified < target {
            println!(
                "W10i prefill progress partition={} version={certified} target={target}",
                partition.value()
            );
            next_progress = certified + 4_096;
        }
    }
    if let Some(key) = control_key {
        retry_w10i(|| client.delete(key.clone(), None)).await;
        wait_w10i_get(client, key, None).await;
    }
    println!(
        "W10i prefill certified partition={} version={certified} target={target} incomplete_items={incomplete}",
        partition.value()
    );
}

fn prefill_transient(error: &ClientError) -> bool {
    matches!(
        error.code(),
        ErrorCode::Unavailable | ErrorCode::DeadlineExceeded
    )
}

fn prefill_version(
    outcome: BatchItemOutcome,
    partition: PartitionId,
) -> Result<Option<u64>, ClientError> {
    match outcome.result {
        Ok(result) => {
            let receipt = outcome.receipt.expect("prefill requires an owner receipt");
            assert_eq!(receipt.state, BatchItemState::Confirmed);
            assert_eq!(receipt.partition_id, partition.value());
            let version = receipt
                .applied
                .expect("prefill requires a certified version");
            Ok(result
                .mutation
                .expect("prefill requires a mutation")
                .applied
                .then_some(version.version))
        }
        Err(error) if prefill_transient(&error) => Ok(None),
        Err(error) => Err(error),
    }
}

#[test]
fn prefill_counts_only_confirmed_mutations_through_partial_failures() {
    use hydracache_client_hc2::{
        AppliedVersion, BatchItemReceipt, BatchItemResult, MutationResult, RetryAdvice,
    };

    let partition = PartitionId::new(27);
    let receipt = BatchItemReceipt {
        partition_id: partition.value(),
        state: BatchItemState::Confirmed,
        applied: Some(AppliedVersion {
            epoch: 3,
            version: 45,
        }),
    };
    let outcome = |applied| BatchItemOutcome {
        item_id: 1,
        topology_epoch: 3,
        result: Ok(BatchItemResult {
            item_id: 1,
            value: None,
            mutation: Some(MutationResult { applied }),
        }),
        receipt: Some(receipt),
    };
    assert_eq!(prefill_version(outcome(true), partition).unwrap(), Some(45));
    assert_eq!(prefill_version(outcome(false), partition).unwrap(), None);
    let failed = |code| BatchItemOutcome {
        result: Err(ClientError::new(code, RetryAdvice::Never, "fixture")),
        receipt: None,
        ..outcome(false)
    };
    for code in [ErrorCode::DeadlineExceeded, ErrorCode::Unavailable] {
        assert_eq!(prefill_version(failed(code), partition).unwrap(), None);
    }
    assert_eq!(
        prefill_version(failed(ErrorCode::InvalidRequest), partition)
            .unwrap_err()
            .code(),
        ErrorCode::InvalidRequest
    );
}

pub(super) struct PackagedWorkload<'a> {
    commands: &'a PackageCommands<'a>,
    children: [ChildGuard; 2],
    limit: usize,
    checkpoints: Vec<serde_json::Value>,
}

impl<'a> PackagedWorkload<'a> {
    pub(super) async fn start(
        commands: &'a PackageCommands<'a>,
        cluster: &MemberCluster,
        limit: usize,
        started: tokio::time::Instant,
    ) -> Self {
        let origin = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_millis()
            - started.elapsed().as_millis();
        let mut children = SDKS.map(|sdk| {
            commands.spawn(
                sdk,
                "load",
                cluster.spec.addresses[11],
                "load",
                &[origin.to_string()],
            )
        });
        for (sdk, child) in SDKS.iter().zip(&mut children) {
            await_java_marker(&mut child.0, commands.root, &format!("{sdk}-load.ready")).await;
        }
        Self {
            commands,
            children,
            limit,
            checkpoints: Vec::new(),
        }
    }

    pub(super) async fn checkpoint(&mut self, label: &str, reader: &Hc2Client) {
        let mut entries = Vec::new();
        for sdk in SDKS {
            let root = self.commands.root.to_owned();
            let limit = self.limit;
            let selected = tokio::task::spawn_blocking(move || {
                let mut first = None;
                let mut last = None;
                for round in replay(&root, sdk, false, limit) {
                    let round = round.unwrap_or_else(|error| panic!("{sdk} load ledger: {error}"));
                    if round.complete() {
                        if first.is_none() {
                            first = Some(round);
                        } else {
                            last = Some(round);
                        }
                    }
                }
                [first, last].into_iter().flatten().collect::<Vec<_>>()
            })
            .await
            .unwrap();
            let last = selected
                .last()
                .expect("packaged SDK has no confirmed round at checkpoint");
            reconcile(reader, &selected).await;
            entries.push(serde_json::json!({"sdk": sdk, "keys": selected.len() * 2, "last_completed_ms": last.end}));
        }
        println!("W10i packaged workload checkpoint {label}: {entries:?}");
        self.checkpoints
            .push(serde_json::json!({"label": label, "verified": entries}));
    }

    pub(super) async fn finish(
        mut self,
        reader: &Hc2Client,
        windows: &ledger::Windows,
        watermarks: &[[u64; 2]],
    ) {
        File::create_new(self.commands.root.join("packaged-load.stop")).unwrap();
        let mut summaries = Vec::new();
        for (index, sdk) in SDKS.iter().enumerate() {
            let status = super::child_exit(&mut self.children[index].0).await;
            let log = std::fs::read_to_string(self.commands.root.join(format!("{sdk}-load.log")))
                .unwrap();
            assert!(status.success(), "packaged {sdk} load failed: {log}");
            print!("{log}");
            let mut coverage = ledger::Coverage::default();
            let mut chunk = Vec::with_capacity(AUDIT_CHUNK);
            for round in replay(self.commands.root, sdk, true, self.limit) {
                let round = round.unwrap_or_else(|error| panic!("{sdk} load ledger: {error}"));
                coverage
                    .observe(&round, windows)
                    .unwrap_or_else(|error| panic!("{sdk}: {error}"));
                chunk.push(round);
                if chunk.len() == AUDIT_CHUNK {
                    reconcile(reader, &chunk).await;
                    chunk.clear();
                }
            }
            reconcile(reader, &chunk).await;
            let progress = coverage
                .finish(windows)
                .unwrap_or_else(|error| panic!("{sdk}: {error}"));
            let root = self.commands.root;
            summaries.push(serde_json::json!({
                "sdk": sdk, "progress": progress,
                "ledger_sha256": imap_hc2_campaign::digest_file(&root.join(format!("{sdk}-load.tsv"))).unwrap(),
                "plan_sha256": imap_hc2_campaign::digest_file(&root.join(format!("{sdk}-load.plan"))).unwrap(),
            }));
        }
        let report = serde_json::json!({
            "schema_version": 2, "sdk": summaries, "checkpoints": self.checkpoints,
            "watermarks": watermarks, "windows": windows,
        });
        let file = File::create_new(self.commands.root.join("packaged-workload.json")).unwrap();
        serde_json::to_writer_pretty(&file, &report).unwrap();
        file.sync_all().unwrap();
        println!("W10i packaged load reconciled: {report}");
    }
}

fn replay(
    root: &Path,
    sdk: &str,
    sealed: bool,
    limit: usize,
) -> ledger::Replay<BufReader<File>, BufReader<File>> {
    let open =
        |suffix| BufReader::new(File::open(root.join(format!("{sdk}-load.{suffix}"))).unwrap());
    ledger::Replay::new(open("tsv"), open("plan"), sealed, limit, sdk)
}

async fn reconcile(reader: &Hc2Client, rounds: &[ledger::Round]) {
    let keys = rounds
        .iter()
        .flat_map(|round| round.keys.iter().zip(round.allowed))
        .collect::<Vec<_>>();
    for chunk in keys.chunks(64) {
        let outcomes = retry_w10i(|| async {
            let operations = chunk
                .iter()
                .map(|(key, _)| BatchOperation::Get {
                    key: (0..key.len())
                        .step_by(2)
                        .map(|index| u8::from_str_radix(&key[index..index + 2], 16).unwrap())
                        .collect::<Vec<_>>()
                        .into(),
                })
                .collect();
            let outcomes = reader.batch_outcomes(operations, None).await?;
            for outcome in &outcomes {
                outcome.result.as_ref().map_err(Clone::clone)?;
            }
            Ok(outcomes)
        })
        .await;
        assert_eq!(outcomes.len(), chunk.len());
        for (outcome, (key, allowed)) in outcomes.into_iter().zip(chunk) {
            let receipt = outcome.receipt.unwrap();
            assert_eq!(receipt.state, BatchItemState::Confirmed);
            assert!(receipt.applied.is_some());
            let value = outcome.result.unwrap().value;
            assert!(
                ledger::admits(*allowed, value.as_ref().map(|value| value.value.as_ref())),
                "independent readback for {key} conflicts with packaged load history"
            );
        }
    }
}
