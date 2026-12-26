//! The peer can apply a proposal before its transport replies.
use super::*;
use tokio::sync::mpsc::{self, UnboundedSender};

struct HeldSend {
    delivered: UnboundedSender<RaftWireMessage>,
    release: Semaphore,
    finished: UnboundedSender<bool>,
}

struct End<'a>(&'a UnboundedSender<bool>, bool);
impl Drop for End<'_> {
    fn drop(&mut self) {
        let _ = self.0.send(self.1);
    }
}

#[async_trait::async_trait]
impl RaftMessageSink for HeldSend {
    async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
        let hold = message.decode().unwrap().get_msg_type() == MessageType::MsgPropose;
        self.delivered.send(message).unwrap();
        if hold {
            let mut end = End(&self.finished, false);
            self.release.acquire().await.unwrap().forget();
            end.1 = true;
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Finish {
    Conflict,
    Success,
    Abort,
    Timeout,
    BackgroundTimeout,
    Queued,
}

async fn held_send(finish: Finish) {
    let mut group = Group::new().await;
    let [wanted, other] = prepare_requested(&mut group);
    let targets = targets_of(&wanted);
    let Group {
        mut cluster,
        fixture,
        ..
    } = group;
    let voter = cluster.node(2);
    let leader = cluster.node(1);
    let (delivered, mut incoming) = mpsc::unbounded_channel();
    let (finished, mut ended) = mpsc::unbounded_channel();
    let hold = Arc::new(HeldSend {
        delivered,
        release: Semaphore::new(0),
        finished,
    });
    let sink: Arc<dyn RaftMessageSink> = hold.clone();
    let start = Instant::now();
    let mut attempt = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
    let read = next_packet(
        attempt.as_mut(),
        &mut incoming,
        2,
        MessageType::MsgReadIndex,
    )
    .await;
    cluster.drain_until_idle([read]);
    if finish == Finish::Queued {
        // A second metadata operation already occupies the first position
        // in this peer's outbound queue. Start must not discard the tail.
        voter
            .propose_value_prefix(PartitionValuePrefix {
                partition: fixture.partition,
                epoch: ClusterEpoch::new(3),
                version: 1,
                previous: [0; 32],
                digest: [12; 32],
            })
            .unwrap();
    }
    let packet = next_packet(attempt.as_mut(), &mut incoming, 2, MessageType::MsgPropose).await;
    let decode = |m: &RaftWireMessage| {
        RaftMetadataCommandEnvelope::decode(&m.decode().unwrap().entries[0].data)
            .unwrap()
            .command
    };
    let expected = RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
        id: wanted.id,
        scope: wanted.scope,
        sync_backups: wanted.sync_backups,
        tasks: wanted.tasks.clone(),
    });
    if finish == Finish::Queued {
        assert_ne!(decode(&packet), expected)
    } else {
        assert_eq!(decode(&packet), expected)
    }
    match finish {
        Finish::Abort => drop(attempt),
        Finish::Timeout => assert_start_refused(attempt.await, "primary wave decision timed out"),
        _ => {
            let conflict = matches!(finish, Finish::Conflict | Finish::Queued);
            if conflict {
                leader
                    .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                        id: other.id,
                        scope: other.scope,
                        sync_backups: other.sync_backups,
                        tasks: other.tasks.clone(),
                    })
                    .unwrap();
                cluster.drain_until_idle(leader.take_outbound_messages());
                cluster.tick_node(1);
            }
            cluster.drain_until_idle([packet]);
            cluster.tick_node(1);
            let actual = voter
                .partition_snapshot()
                .unwrap()
                .primary_rebalance
                .unwrap();
            if conflict {
                assert_eq!(actual, other);
                assert_start_refused(
                    attempt.await,
                    "primary wave conflicts with the requested tasks",
                );
            } else {
                assert_eq!(actual, wanted);
                assert_eq!(attempt.await.unwrap(), wanted);
            }
            assert!(start.elapsed() < Duration::from_millis(50));
            assert!(ended.try_recv().is_err());
            if finish != Finish::BackgroundTimeout {
                hold.release.add_permits(1);
            }
        }
    }
    let sent = ended.recv().await.unwrap();
    let timed_out = matches!(finish, Finish::Timeout | Finish::BackgroundTimeout);
    assert_eq!(sent, !timed_out && finish != Finish::Abort);
    if timed_out {
        assert_eq!(start.elapsed(), WRITE_WAIT)
    } else {
        assert!(start.elapsed() < Duration::from_millis(50));
    }
    if finish == Finish::Queued {
        let next = incoming.recv().await.unwrap();
        assert_eq!(decode(&next), expected);
        hold.release.add_permits(1);
        assert!(ended.recv().await.unwrap());
        cluster.drain_until_idle([next]);
        cluster.tick_node(1);
        assert_eq!(
            voter
                .partition_snapshot()
                .unwrap()
                .primary_rebalance
                .unwrap(),
            other
        );
    }
    assert!(incoming.try_recv().is_err());
    eprintln!(
        "PLAN016 held_send={finish:?} sent={sent} elapsed_us={}",
        start.elapsed().as_micros()
    );
}

#[tokio::test(start_paused = true)]
async fn plan016_held_send_does_not_mask_a_decision_or_discard_the_batch() {
    for finish in [Finish::Conflict, Finish::Success, Finish::Queued] {
        held_send(finish).await;
    }
}
#[tokio::test(start_paused = true)]
async fn plan016_held_send_respects_cancellation_and_the_original_deadline() {
    for finish in [Finish::Abort, Finish::Timeout, Finish::BackgroundTimeout] {
        held_send(finish).await;
    }
}
