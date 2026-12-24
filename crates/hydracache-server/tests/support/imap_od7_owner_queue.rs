//! Paired, stock-server paced GET controls. Status calls and receipt writes run
//! outside the timed block, after every issued request has completed.

use std::collections::BTreeMap;
use std::io::{BufWriter, Write};

use super::*;
use crate::imap_od7_read_refusal::{agreed_leader, leaders, Leader};
use crate::{connect_w10i, MemberCluster};

const RATES: [u8; 3] = [50, 65, 80];
const BLOCK_SAMPLES: usize = 1_024;
const CONTINUOUS_SAMPLES: usize = 10_000;
const WARMUP: u64 = 256;
const WINDOW_NS: u64 = 100_000_000;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Control {
    SameConnections,
    SwitchedConnections,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
struct Block {
    control: Control,
    continuous: bool,
    repeat: usize,
    arm: usize,
    set: usize,
}

fn blocks(reverse: bool) -> Vec<Block> {
    use Control::{SameConnections, SwitchedConnections};
    let mut controls = [SameConnections, SwitchedConnections];
    if reverse {
        controls.reverse();
    }
    let mut blocks = Vec::new();
    for control in controls {
        for (continuous, repeats) in [(false, 4), (true, 1)] {
            for repeat in 0..repeats {
                let arms = if reverse ^ (repeat % 2 != 0) {
                    [1, 0]
                } else {
                    [0, 1]
                };
                for arm in arms {
                    let set = match control {
                        SameConnections => usize::from(reverse),
                        SwitchedConnections => arm ^ usize::from(reverse),
                    };
                    blocks.push(Block {
                        control,
                        continuous,
                        repeat,
                        arm,
                        set,
                    });
                }
            }
        }
    }
    blocks
}

fn stable_authority<'a>(
    before: &'a [Option<Leader>],
    after: &[Option<Leader>],
) -> Option<&'a Leader> {
    agreed_leader(before).filter(|leader| agreed_leader(after) == Some(*leader))
}

#[derive(Debug, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Outcome {
    Confirmed,
    WrongValue,
    Missing,
    Refused { code: String },
}

#[derive(Debug, Serialize)]
struct Sample {
    sequence: usize,
    scheduled_ns: u64,
    released_ns: u64,
    first_poll_ns: u64,
    completed_ns: u64,
    outcome: Outcome,
}

#[derive(Debug, Default, Serialize)]
struct Window {
    releases: usize,
    first_polls: usize,
    completions: usize,
    outstanding_at_end: usize,
}

#[derive(Debug, Default, Serialize)]
struct OwnerStats {
    assigned: usize,
    issued: usize,
    completed: usize,
    errors: usize,
    unissued: usize,
    peak_outstanding: usize,
    // Half-open busy periods. Gaps between these periods had no active SDK call.
    busy_periods_ns: Vec<[u64; 2]>,
    windows_100ms: Vec<Window>,
}

fn elapsed_ns(started: Instant) -> u64 {
    started.elapsed().as_nanos() as u64
}

fn summarize(owners: usize, assigned: usize, samples: &[Sample]) -> Vec<OwnerStats> {
    assert!(samples.len() <= assigned);
    let mut stats: Vec<_> = (0..owners).map(|_| OwnerStats::default()).collect();
    let mut events: Vec<BTreeMap<u64, i64>> = vec![BTreeMap::new(); owners];
    for sequence in 0..assigned {
        stats[sequence % owners].assigned += 1;
    }
    let mut window_count = 0;
    for (expected_sequence, sample) in samples.iter().enumerate() {
        assert_eq!(sample.sequence, expected_sequence);
        assert!(sample.scheduled_ns <= sample.released_ns);
        assert!(sample.released_ns <= sample.first_poll_ns);
        assert!(sample.first_poll_ns <= sample.completed_ns);
        window_count = window_count.max((sample.completed_ns / WINDOW_NS) as usize + 1);
    }
    for owner in &mut stats {
        owner
            .windows_100ms
            .resize_with(window_count, Window::default);
    }
    for sample in samples {
        let slot = sample.sequence % owners;
        let owner = &mut stats[slot];
        owner.issued += 1;
        owner.completed += 1;
        owner.errors += usize::from(!matches!(sample.outcome, Outcome::Confirmed));
        owner.windows_100ms[(sample.released_ns / WINDOW_NS) as usize].releases += 1;
        owner.windows_100ms[(sample.first_poll_ns / WINDOW_NS) as usize].first_polls += 1;
        owner.windows_100ms[(sample.completed_ns / WINDOW_NS) as usize].completions += 1;
        *events[slot].entry(sample.first_poll_ns).or_default() += 1;
        *events[slot].entry(sample.completed_ns).or_default() -= 1;
    }
    for (owner, events) in stats.iter_mut().zip(events) {
        owner.unissued = owner.assigned - owner.issued;
        let mut outstanding = 0_i64;
        let mut busy_since = 0;
        for (time, delta) in events {
            let after = outstanding + delta;
            assert!(after >= 0);
            if outstanding == 0 && after > 0 {
                busy_since = time;
            } else if outstanding > 0 && after == 0 {
                owner.busy_periods_ns.push([busy_since, time]);
            }
            owner.peak_outstanding = owner.peak_outstanding.max(after as usize);
            outstanding = after;
        }
        assert_eq!(outstanding, 0);
        let mut outstanding = 0;
        for window in &mut owner.windows_100ms {
            outstanding += window.first_polls;
            outstanding -= window.completions;
            window.outstanding_at_end = outstanding;
        }
    }
    stats
}

async fn get(workload: &Workload, transport: &[Hc2Client], sequence: usize) -> Outcome {
    let owner = sequence % transport.len();
    let key = pick(
        &workload.targets[owner].point,
        (sequence / transport.len()) as u64,
    );
    match transport[owner].get(key, None).await {
        Ok(Some(value)) if value.value == workload.payload => Outcome::Confirmed,
        Ok(Some(_)) => Outcome::WrongValue,
        Ok(None) => Outcome::Missing,
        Err(error) => Outcome::Refused {
            code: format!("{:?}", error.code()),
        },
    }
}

async fn issue<F, Fut>(
    samples: usize,
    interval: Duration,
    limit: usize,
    operation: F,
) -> Vec<Sample>
where
    F: Fn(usize) -> Fut,
    Fut: std::future::Future<Output = Outcome> + Send + 'static,
{
    let permits = Arc::new(tokio::sync::Semaphore::new(limit));
    let mut tasks = Vec::with_capacity(samples);
    let started = Instant::now();
    for sequence in 0..samples {
        let offset = interval * u32::try_from(sequence).expect("sample offset");
        tokio::time::sleep_until(started + offset).await;
        let released_ns = elapsed_ns(started);
        let Ok(permit) = permits.clone().try_acquire_owned() else {
            break;
        };
        let operation = operation(sequence);
        tasks.push(tokio::spawn(async move {
            let _permit = permit;
            let first_poll_ns = elapsed_ns(started);
            let outcome = operation.await;
            Sample {
                sequence,
                scheduled_ns: offset.as_nanos() as u64,
                released_ns,
                first_poll_ns,
                completed_ns: elapsed_ns(started),
                outcome,
            }
        }));
    }
    let mut rows = Vec::with_capacity(tasks.len());
    for task in tasks {
        rows.push(task.await.unwrap());
    }
    rows
}

#[derive(Serialize)]
struct Socket {
    set: usize,
    slot: usize,
    node_id: String,
    opened_index: usize,
    endpoint: SocketAddr,
}

fn write_jsonl(out: &mut impl Write, value: &impl Serialize) {
    serde_json::to_writer(&mut *out, value).unwrap();
    out.write_all(b"\n").unwrap();
    out.flush().unwrap();
}

pub(crate) async fn run(env: &Od7Env, inputs: &Od7Cluster<'_>, cluster: &MemberCluster) {
    let trial = std::env::var("HYDRACACHE_OD7_OWNER_AA_TRIAL").unwrap();
    let reverse = match trial.as_str() {
        "1" => false,
        "2" => true,
        _ => panic!("HYDRACACHE_OD7_OWNER_AA_TRIAL must be 1 or 2"),
    };
    let mut output = BufWriter::new(
        std::fs::File::create_new(env.run_dir.join("owner-queue-aa.jsonl")).unwrap(),
    );
    rtt_preflight(env, inputs).await;
    let workload = Workload::new("read", "owner", 128, inputs, env.seed)
        .await
        .expect("owner queue keys");
    let saturation = workload
        .saturation(env.samples, |_, _| {})
        .await
        .expect("stock saturation");
    let http = reqwest::Client::new();
    let mut rates = RATES;
    if reverse {
        rates.reverse();
    }
    let mut connections = Vec::new();
    let mut sockets = Vec::new();
    for set in 0..2 {
        let mut clients = Vec::new();
        for (slot, adapter) in cluster.adapters.iter().enumerate() {
            clients.push(connect_w10i(adapter, "w10i").await);
            sockets.push(Socket {
                set,
                slot,
                node_id: cluster.spec.names[slot].clone(),
                opened_index: sockets.len(),
                endpoint: cluster.spec.addresses[9 + slot],
            });
        }
        connections.push(Arc::new(clients));
    }
    write_jsonl(
        &mut output,
        &serde_json::json!({
            "trial": trial, "seed": env.seed, "saturation_ops_sec": saturation.ops_per_sec,
            "saturation_concurrency": saturation.concurrency, "rate_order": rates,
            "warmup": WARMUP, "limit": MAX_IN_FLIGHT, "sockets": sockets,
            "status_poll_order": cluster.spec.names,
        }),
    );

    for percent in rates {
        let rate = saturation.ops_per_sec * f64::from(percent) / 100.0;
        let interval = Duration::from_secs_f64(1.0 / rate);
        for block in blocks(reverse) {
            let transport = &connections[block.set];
            for sequence in 0..WARMUP {
                let outcome = get(&workload, transport, sequence as usize).await;
                assert!(
                    matches!(outcome, Outcome::Confirmed),
                    "warm-up: {outcome:?}"
                );
            }
            let before = leaders(&http, cluster).await;
            let assigned = if block.continuous {
                CONTINUOUS_SAMPLES
            } else {
                BLOCK_SAMPLES
            };
            let rows = issue(assigned, interval, MAX_IN_FLIGHT, |sequence| {
                let workload = workload.clone();
                let transport = transport.clone();
                async move { get(&workload, &transport, sequence).await }
            })
            .await;
            let after = leaders(&http, cluster).await;
            let stats = summarize(transport.len(), assigned, &rows);
            write_jsonl(
                &mut output,
                &serde_json::json!({
                    "percent": percent, "rate": rate, "block": block, "before": before, "after": after,
                    "stable_authority": stable_authority(&before, &after), "assigned": assigned,
                    "cap_hit": rows.len() < assigned, "owners": stats, "samples": rows,
                }),
            );
            println!(
                "OD-7 A/A {percent}% {block:?}: {}/{} issued",
                rows.len(),
                assigned
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocks_balance_order_and_swap_physical_connections() {
        let forward = blocks(false);
        let reverse = blocks(true);
        assert_eq!(forward.len(), 20);
        assert_eq!(reverse.len(), 20);
        for control in [Control::SameConnections, Control::SwitchedConnections] {
            for (schedule, reversed) in [(&forward, false), (&reverse, true)] {
                let selected: Vec<_> = schedule.iter().filter(|b| b.control == control).collect();
                for (index, pair) in selected.chunks_exact(2).enumerate() {
                    let [left, right] = pair else { unreachable!() };
                    let first = (index % 2) ^ usize::from(reversed);
                    assert_eq!((left.arm, right.arm), (first, 1 - first));
                    assert_eq!(left.repeat, right.repeat);
                    assert_eq!(left.continuous, index == 4);
                    assert_eq!(left.set == right.set, control == Control::SameConnections);
                }
            }
        }
        assert_eq!(forward[0].control, reverse[10].control);
        for schedule in [&forward, &reverse] {
            assert_eq!(schedule.first().unwrap().set, 0);
        }
    }

    #[test]
    fn changed_term_or_disagreement_invalidates_authority() {
        let leader = Leader {
            node_id: "leader".into(),
            term: 4,
            epoch: 2,
        };
        let stable = vec![Some(leader.clone()); 3];
        let term_changed = vec![
            Some(Leader {
                term: 5,
                ..leader.clone()
            });
            3
        ];
        assert_eq!(stable_authority(&stable, &stable), Some(&leader));
        assert_eq!(stable_authority(&stable, &term_changed), None);
        assert_eq!(stable_authority(&stable, &[stable[0].clone(), None]), None);
    }

    #[test]
    fn queue_reconstruction_balances_assignments_overlap_and_empty_periods() {
        let sample = |sequence, first_poll_ns, completed_ns, outcome| Sample {
            sequence,
            scheduled_ns: 0,
            released_ns: 0,
            first_poll_ns,
            completed_ns,
            outcome,
        };
        let rows = [
            sample(0, 10, WINDOW_NS + 2, Outcome::Confirmed),
            sample(1, 11, 11, Outcome::Missing),
            sample(2, 20, WINDOW_NS + 3, Outcome::WrongValue),
            sample(3, 11, 12, Outcome::Confirmed),
            sample(4, WINDOW_NS + 3, WINDOW_NS + 5, Outcome::Confirmed),
            sample(
                5,
                15,
                17,
                Outcome::Refused {
                    code: "DeadlineExceeded".into(),
                },
            ),
        ];
        let stats = summarize(2, 9, &rows);
        assert_eq!(stats[0].peak_outstanding, 2);
        assert_eq!(stats[0].busy_periods_ns, [[10, WINDOW_NS + 5]]);
        assert_eq!(stats[1].peak_outstanding, 1);
        assert_eq!(stats[1].busy_periods_ns, [[11, 12], [15, 17]]);
        assert_eq!(stats[0].windows_100ms[0].outstanding_at_end, 2);
        assert_eq!(stats[0].windows_100ms[1].outstanding_at_end, 0);
        assert_eq!(stats[1].windows_100ms[0].completions, 3);
        assert_eq!(stats[1].windows_100ms[0].releases, 3);
        assert_eq!(
            (
                stats[0].assigned,
                stats[0].issued,
                stats[0].completed,
                stats[0].errors,
                stats[0].unissued
            ),
            (5, 3, 3, 1, 2)
        );
        assert_eq!(
            (
                stats[1].assigned,
                stats[1].issued,
                stats[1].completed,
                stats[1].errors,
                stats[1].unissued
            ),
            (4, 3, 3, 2, 1)
        );
    }

    #[tokio::test(start_paused = true)]
    async fn cap_keeps_issued_outcomes_and_marks_remaining_sequence() {
        let rows = issue(3, Duration::from_millis(100), 1, |_| async {
            tokio::time::sleep(Duration::from_millis(300)).await;
            Outcome::Refused {
                code: "DeadlineExceeded".into(),
            }
        })
        .await;
        assert_eq!(rows.len(), 1);
        assert!(rows[0].completed_ns - rows[0].first_poll_ns >= 300_000_000);
        let stats = summarize(1, 3, &rows);
        assert_eq!(stats[0].unissued, 2);
        assert_eq!(stats[0].errors, 1);
    }
}
