//! Private V2 evidence from the running FirstRead measurement.

#![cfg_attr(not(feature = "od7-r9"), allow(dead_code))]

use super::super::ax42_timer::monotonic_ns;
use super::super::measurement::{AdmissionReceipts, Attempt};
use hydracache_client_hc2::Hc2Client;
use serde_json::{json, Value};
use std::io::{self, Read, Write};
use std::net::Shutdown;
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

const CHANNEL_TIMEOUT: Duration = Duration::from_secs(2);

pub(crate) struct Receipts {
    stream: UnixStream,
    member_pids: [u32; 3],
    lost: Arc<AtomicBool>,
    expecting_ack: Arc<AtomicBool>,
    ack: Mutex<mpsc::Receiver<()>>,
    watchdog: Option<JoinHandle<()>>,
}

impl Receipts {
    pub(crate) fn connect(
        socket: &Path,
        run_id: &str,
        registration_sha256: &str,
        member_pids: [u32; 3],
        clients: &[Hc2Client],
    ) -> io::Result<Self> {
        Self::register(
            UnixStream::connect(socket)?,
            member_pids,
            json!({
                "event": "identity", "at_ns": monotonic_ns(), "run_id": run_id,
                "registration_sha256": registration_sha256, "member_pids": member_pids,
                "sdk": sdk_snapshot(clients),
            }),
        )
    }

    fn register(stream: UnixStream, member_pids: [u32; 3], identity: Value) -> io::Result<Self> {
        // Bound both admission and backpressure. A blocked receiver must stop work.
        stream.set_write_timeout(Some(CHANNEL_TIMEOUT))?;
        let lost = Arc::new(AtomicBool::new(false));
        let state = lost.clone();
        let expecting_ack = Arc::new(AtomicBool::new(false));
        let expected = expecting_ack.clone();
        let (send_ack, ack) = mpsc::sync_channel(1);
        let mut reader = stream.try_clone()?;
        let watchdog = thread::Builder::new()
            .name("od7-v2-control".into())
            .spawn(move || {
                // STOP, EOF and unexpected control bytes all revoke the channel.
                let mut first = [0];
                let mut rest = [0; 2];
                while reader.read_exact(&mut first).is_ok()
                    && first == *b"O"
                    && expected.swap(false, Ordering::AcqRel)
                    && reader.read_exact(&mut rest).is_ok()
                    && rest == *b"K\n"
                    && send_ack.try_send(()).is_ok()
                {}
                state.store(true, Ordering::Release);
            })?;
        let receipts = Self {
            stream,
            member_pids,
            lost,
            expecting_ack,
            ack: Mutex::new(ack),
            watchdog: Some(watchdog),
        };
        receipts.barrier(identity).map_err(io::Error::other)?;
        Ok(receipts)
    }

    pub(crate) fn check(&self) -> Result<(), String> {
        if self.lost.load(Ordering::Acquire) {
            return Err("v2_receipt_lost".into());
        }
        Ok(())
    }

    pub(super) fn send(&self, event: Value) -> Result<(), String> {
        self.check()?;
        if let Err(error) = write_event(&self.stream, event) {
            self.lost.store(true, Ordering::Release);
            return Err(format!("V2 receipt write: {error}"));
        }
        self.check()
    }

    pub(super) fn barrier(&self, event: Value) -> Result<(), String> {
        if self.expecting_ack.swap(true, Ordering::AcqRel) {
            return Err("overlapping V2 barriers".into());
        }
        self.send(event)?;
        if self
            .ack
            .lock()
            .unwrap()
            .recv_timeout(CHANNEL_TIMEOUT)
            .is_err()
        {
            self.lost.store(true, Ordering::Release);
            return Err("V2 owner closed or did not acknowledge the barrier".into());
        }
        self.check()
    }

    pub(crate) fn finish(self, clients: &[Hc2Client]) -> Result<(), String> {
        self.barrier(
            json!({"event": "complete", "at_ns": monotonic_ns(), "sdk": sdk_snapshot(clients)}),
        )
    }

    pub(super) fn status(
        &self,
        label: &str,
        slot: usize,
        member: &str,
        row: &Value,
        clients: &[Hc2Client],
    ) -> Result<(), String> {
        let mut event = json!({"event": "status", "at_ns": row["at_ns"], "label": label,
            "slot": slot, "member": member, "pid": self.member_pids[slot], "row": row});
        if label == "native-before" && slot == 2 {
            event["sdk"] = json!(sdk_snapshot(clients));
            self.barrier(event)
        } else {
            self.send(event)
        }
    }
}

impl Drop for Receipts {
    fn drop(&mut self) {
        let _ = self.stream.shutdown(Shutdown::Both);
        if let Some(watchdog) = self.watchdog.take() {
            let _ = watchdog.join();
        }
    }
}

pub(crate) fn sdk_snapshot(clients: &[Hc2Client]) -> Vec<Value> {
    clients
        .iter()
        .map(|client| {
            let m = client.metrics();
            json!({"submitted": m.submitted, "completed": m.completed, "failed": m.failed,
            "cancelled": m.cancelled, "late": m.late_responses, "pending": m.pending_invocations})
        })
        .collect()
}

fn write_event(mut stream: &UnixStream, event: Value) -> io::Result<()> {
    let mut line = serde_json::to_vec(&event)?;
    line.push(b'\n');
    stream.write_all(&line)
}

pub(super) struct PhaseReceipts<'a> {
    pub(super) sink: &'a Receipts,
    pub(super) phase: &'a str,
    pub(super) clients: &'a [Hc2Client],
    pub(super) stop_file: &'a Path,
}

impl PhaseReceipts<'_> {
    pub(super) fn preload_start(&self) -> Result<(), String> {
        self.sink
            .send(json!({"event": "preload_start", "phase": self.phase, "at_ns": monotonic_ns()}))
    }

    pub(super) fn preload_end(&self, confirmed: usize) -> Result<(), String> {
        self.sink.barrier(json!({"event": "preload_end", "phase": self.phase, "at_ns": monotonic_ns(), "confirmed": confirmed, "sdk": sdk_snapshot(self.clients)}))
    }
}

impl AdmissionReceipts for PhaseReceipts<'_> {
    fn lost(&self) -> bool {
        self.sink.check().is_err()
    }

    fn stop_before_admission(&self) -> Option<&'static str> {
        if self.lost() {
            return Some("v2_receipt_lost");
        }
        match self.stop_file.symlink_metadata() {
            Ok(_) => Some("v3_stop_marker"),
            Err(error) if error.kind() == io::ErrorKind::NotFound => None,
            Err(_) => Some("v3_stop_marker_unreadable"),
        }
    }

    fn issued(&self, id: u64) -> bool {
        self.sink
            .send(
                json!({"event": "issued", "phase": self.phase, "at_ns": monotonic_ns(), "id": id}),
            )
            .is_ok()
    }

    fn terminal(&self, row: &Attempt) {
        let outcome = if row.sample().is_some() {
            "ok"
        } else {
            "error"
        };
        let _ = self.sink.send(json!({"event": "terminal", "phase": self.phase, "at_ns": monotonic_ns(), "id": row.id, "outcome": outcome}));
    }

    fn closed(&self) {
        let _ = self
            .sink
            .send(json!({"event": "closed", "phase": self.phase, "at_ns": monotonic_ns()}));
    }

    fn drained(&self, active: usize) {
        let _ = self.sink.barrier(json!({"event": "drained", "phase": self.phase, "at_ns": monotonic_ns(), "active": active, "sdk": sdk_snapshot(self.clients)}));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::imap_od7::i5::{ns, preload_owner, run_phase_recorded, Mode};
    use std::io::{BufRead, BufReader};

    fn event(reader: &mut BufReader<UnixStream>, name: &str) -> Value {
        let mut line = String::new();
        assert!(reader.read_line(&mut line).unwrap() > 0);
        let row: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(row["event"], name);
        row
    }

    fn pair() -> (UnixStream, BufReader<UnixStream>) {
        let (worker, owner) = UnixStream::pair().unwrap();
        owner.set_read_timeout(Some(CHANNEL_TIMEOUT)).unwrap();
        (worker, BufReader::new(owner))
    }

    #[derive(Debug, PartialEq, Eq)]
    enum Boundary2Ack {
        OnTime,
        Missing,
        Late,
    }

    fn write_boundary2_ack(owner: &mut BufReader<UnixStream>) -> (u64, u64) {
        let started_ns = monotonic_ns();
        owner.get_mut().write_all(b"OK\n").unwrap();
        (started_ns, monotonic_ns())
    }

    fn check_boundary2_ack(behavior: Boundary2Ack) {
        const ACK_LIMIT: Duration = Duration::from_secs(2);
        const CONTROL_DELAY: Duration = Duration::from_millis(250);
        // Allow for scheduling between releasing the test gate, entering recv_timeout, and recording its return.
        const RETURN_SLACK: Duration = Duration::from_millis(500);
        const TEST_LIMIT: Duration = Duration::from_secs(4);
        assert_eq!(CHANNEL_TIMEOUT, ACK_LIMIT);
        let timeout_ns = ns(ACK_LIMIT);
        let (worker, mut owner) = pair();
        let worker = thread::spawn(move || {
            Receipts::register(worker, [1, 2, 3], json!({"event": "identity"})).unwrap()
        });
        event(&mut owner, "identity");
        owner.get_mut().write_all(b"OK\n").unwrap();
        let sink = worker.join().unwrap();

        // Carry a status timestamp whose hypothetical deadline has already expired.
        let at_ns = monotonic_ns() - timeout_ns - ns(CONTROL_DELAY);
        thread::scope(|scope| {
            let sink = &sink;
            // Let the real socket send complete while preventing entry into recv_timeout.
            let wait_gate = sink.ack.lock().unwrap();
            let (done, completion) = mpsc::channel();
            scope.spawn(move || {
                let called_ns = monotonic_ns();
                let result =
                    sink.status("native-before", 2, "slot2", &json!({"at_ns": at_ns}), &[]);
                done.send((result, called_ns, monotonic_ns())).unwrap();
            });
            let status = event(&mut owner, "status");
            let received_ns = monotonic_ns();
            assert_eq!(status["label"], "native-before");
            assert_eq!(status["slot"], 2);
            assert_eq!(status["pid"], 3);
            assert_eq!(status["at_ns"], at_ns);
            assert_eq!(status["row"]["at_ns"], at_ns);
            assert_eq!(status["sdk"], json!([]));
            assert!(matches!(
                completion.recv_timeout(CONTROL_DELAY),
                Err(mpsc::RecvTimeoutError::Timeout)
            ));
            // This timestamp bounds the start of the actual wait from below.
            let wait_not_before_ns = monotonic_ns();
            drop(wait_gate);

            let mut ack_write_ns = None;
            if behavior == Boundary2Ack::OnTime {
                assert!(matches!(
                    completion.recv_timeout(CONTROL_DELAY),
                    Err(mpsc::RecvTimeoutError::Timeout)
                ));
                ack_write_ns = Some(write_boundary2_ack(&mut owner));
            }
            let (result, called_ns, returned_ns) = completion.recv_timeout(TEST_LIMIT).unwrap();
            assert!(at_ns + timeout_ns <= called_ns && called_ns <= received_ns);
            assert!(received_ns + ns(CONTROL_DELAY) <= wait_not_before_ns);
            let elapsed_ns = returned_ns - wait_not_before_ns;
            if behavior == Boundary2Ack::OnTime {
                let (ack_started_ns, _) = ack_write_ns.unwrap();
                assert!(wait_not_before_ns + ns(CONTROL_DELAY) <= ack_started_ns);
                assert!(ack_started_ns <= returned_ns && elapsed_ns < timeout_ns);
                assert_eq!(result, Ok(()));
                sink.send(json!({"event": "preload_start"})).unwrap();
                event(&mut owner, "preload_start");
            } else {
                assert!(
                    (timeout_ns..=timeout_ns + ns(RETURN_SLACK)).contains(&elapsed_ns),
                    "boundary 2 wait bound to return was {elapsed_ns} ns"
                );
                assert_eq!(
                    result,
                    Err("V2 owner closed or did not acknowledge the barrier".into())
                );
                if behavior == Boundary2Ack::Late {
                    ack_write_ns = Some(write_boundary2_ack(&mut owner));
                    assert!(returned_ns <= ack_write_ns.unwrap().0);
                    // Confirm that the real watchdog parsed the late ACK before checking revocation.
                    sink.ack
                        .lock()
                        .unwrap()
                        .recv_timeout(CHANNEL_TIMEOUT)
                        .unwrap();
                }
                assert_eq!(sink.check(), Err("v2_receipt_lost".into()));
                assert_eq!(
                    sink.send(json!({"event": "preload_start"})),
                    Err("v2_receipt_lost".into())
                );
            }
            println!(
                "boundary2={behavior:?} at_ns={at_ns} called_ns={called_ns} \
                 received_ns={received_ns} wait_not_before_ns={wait_not_before_ns} \
                 returned_ns={returned_ns} elapsed_ns={elapsed_ns} ack_write_ns={ack_write_ns:?}"
            );
        });
        drop(sink);
        assert_eq!(owner.read_line(&mut String::new()).unwrap(), 0);
    }

    #[test]
    fn v43_boundary2_ack_succeeds_after_the_event_deadline() {
        check_boundary2_ack(Boundary2Ack::OnTime);
    }

    #[test]
    fn v43_boundary2_ack_missing_times_out_after_send() {
        check_boundary2_ack(Boundary2Ack::Missing);
    }

    #[test]
    fn v43_boundary2_ack_late_cannot_restore_the_channel() {
        check_boundary2_ack(Boundary2Ack::Late);
    }

    #[test]
    fn v2_receipts_reject_denied_registration() {
        let (worker, mut owner) = pair();
        let receiver = thread::spawn(move || {
            event(&mut owner, "identity");
            owner.get_mut().write_all(b"STOP\n").unwrap();
        });
        assert!(Receipts::register(worker, [1, 2, 3], json!({"event": "identity"})).is_err());
        receiver.join().unwrap();
    }

    #[tokio::test]
    async fn v2_receipts_follow_admission_close_and_drain() {
        let (worker, mut owner) = pair();
        let receiver = thread::spawn(move || {
            event(&mut owner, "identity");
            owner.get_mut().write_all(b"OK\n").unwrap();
            let status = event(&mut owner, "status");
            assert_eq!(status["slot"], 2);
            assert_eq!(status["pid"], 3);
            assert_eq!(status["at_ns"], status["row"]["at_ns"]);
            owner.get_mut().write_all(b"OK\n").unwrap();
            event(&mut owner, "preload_start");
            assert_eq!(event(&mut owner, "preload_end")["confirmed"], 271);
            owner.get_mut().write_all(b"OK\n").unwrap();
            for name in ["issued", "closed", "terminal", "drained"] {
                let receipt = event(&mut owner, name);
                assert_eq!(receipt["phase"], "inflight_1");
                match name {
                    "issued" => assert_eq!(receipt["id"], 0),
                    "terminal" => {
                        assert_eq!(receipt["id"], 0);
                        assert_eq!(receipt["outcome"], "ok");
                    }
                    "drained" => assert_eq!(receipt["active"], 0),
                    _ => {}
                }
            }
            owner.get_mut().write_all(b"OK\n").unwrap();
            event(&mut owner, "complete");
            owner.get_mut().write_all(b"OK\n").unwrap();
            assert_eq!(owner.read_line(&mut String::new()).unwrap(), 0);
        });
        let sink = Receipts::register(worker, [1, 2, 3], json!({"event": "identity"})).unwrap();
        let dir = tempfile::tempdir().unwrap();
        sink.status(
            "native-before",
            2,
            "slot2",
            &json!({"at_ns": monotonic_ns()}),
            &[],
        )
        .unwrap();
        let receipts = PhaseReceipts {
            sink: &sink,
            phase: "inflight_1",
            clients: &[],
            stop_file: &dir.path().join("stop"),
        };
        receipts.preload_start().unwrap();
        receipts.preload_end(271).unwrap();
        let phase = run_phase_recorded(
            1,
            Mode::Closed,
            1,
            None,
            &AtomicBool::new(false),
            |mut row, start| async move {
                let at = ns(start.elapsed());
                row.primary.start_ns = Some(at);
                row.primary.reply_ns = Some(at);
                row.done_ns = Some(at);
                row
            },
            None,
            Some(&receipts),
        )
        .await
        .unwrap();
        assert!(phase.ledger.samples().is_some());
        assert_eq!(phase.stop_reason, None);
        sink.finish(&[]).unwrap();
        receiver.join().unwrap();
    }

    #[tokio::test]
    async fn v2_receipts_revoke_new_admission_and_preserve_the_admitted_get() {
        let (worker, mut owner) = pair();
        let (started, work_began) = mpsc::channel();
        let receiver = thread::spawn(move || {
            event(&mut owner, "identity");
            owner.get_mut().write_all(b"OK\n").unwrap();
            assert_eq!(event(&mut owner, "issued")["id"], 0);
            work_began.recv_timeout(CHANNEL_TIMEOUT).unwrap();
            owner.get_mut().write_all(b"STOP\n").unwrap();
            // The first denial byte revokes admission. Linux can reset the peer
            // if the worker shuts down the socket with the remaining bytes unread.
            match owner.read_line(&mut String::new()) {
                Ok(0) => {}
                Err(error) if error.kind() == io::ErrorKind::ConnectionReset => {}
                result => panic!("expected a revoked channel, got {result:?}"),
            }
        });
        let sink = Receipts::register(worker, [1, 2, 3], json!({"event": "identity"})).unwrap();
        let dir = tempfile::tempdir().unwrap();
        let receipts = PhaseReceipts {
            sink: &sink,
            phase: "inflight_1",
            clients: &[],
            stop_file: &dir.path().join("stop"),
        };
        let phase = run_phase_recorded(
            2,
            Mode::Closed,
            1,
            None,
            &AtomicBool::new(false),
            |mut row, start| {
                let lost = sink.lost.clone();
                let started = started.clone();
                async move {
                    started.send(()).unwrap();
                    tokio::time::timeout(CHANNEL_TIMEOUT, async {
                        while !lost.load(Ordering::Acquire) {
                            tokio::task::yield_now().await;
                        }
                    })
                    .await
                    .unwrap();
                    let at = ns(start.elapsed());
                    row.primary.start_ns = Some(at);
                    row.primary.reply_ns = Some(at);
                    row.done_ns = Some(at);
                    row
                }
            },
            None,
            Some(&receipts),
        )
        .await
        .unwrap();
        assert_eq!(phase.stop_reason, Some("v2_receipt_lost"));
        assert_eq!(phase.ledger.attempts.len(), 1);
        assert!(phase.ledger.attempts[0].sample().is_some());
        assert_eq!(phase.dispatch.reaps.len(), 1);
        drop(sink);
        receiver.join().unwrap();
    }

    #[tokio::test]
    async fn v2_receipts_stop_marker_closes_get_admission_and_drains() {
        let (worker, mut owner) = pair();
        let receiver = thread::spawn(move || {
            event(&mut owner, "identity");
            owner.get_mut().write_all(b"OK\n").unwrap();
            assert_eq!(event(&mut owner, "issued")["id"], 0);
            assert_eq!(event(&mut owner, "terminal")["id"], 0);
            event(&mut owner, "closed");
            assert_eq!(event(&mut owner, "drained")["active"], 0);
            owner.get_mut().write_all(b"OK\n").unwrap();
            assert_eq!(owner.read_line(&mut String::new()).unwrap(), 0);
        });
        let sink = Receipts::register(worker, [1, 2, 3], json!({"event": "identity"})).unwrap();
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("stop");
        let receipts = PhaseReceipts {
            sink: &sink,
            phase: "inflight_1",
            clients: &[],
            stop_file: &marker,
        };
        let phase = run_phase_recorded(
            2,
            Mode::Closed,
            1,
            None,
            &AtomicBool::new(false),
            |mut row, start| {
                let marker = marker.clone();
                async move {
                    std::fs::write(marker, "stop").unwrap();
                    let at = ns(start.elapsed());
                    row.primary.start_ns = Some(at);
                    row.primary.reply_ns = Some(at);
                    row.done_ns = Some(at);
                    row
                }
            },
            None,
            Some(&receipts),
        )
        .await
        .unwrap();
        assert_eq!(phase.stop_reason, Some("v3_stop_marker"));
        assert_eq!(phase.ledger.attempts.len(), 1);
        assert!(phase.ledger.attempts[0].sample().is_some());
        assert_eq!(phase.dispatch.reaps.len(), 1);
        drop(sink);
        receiver.join().unwrap();
    }

    #[tokio::test]
    async fn v2_receipts_stop_marker_blocks_second_preload_put() {
        let (worker, mut owner) = pair();
        let receiver = thread::spawn(move || {
            event(&mut owner, "identity");
            owner.get_mut().write_all(b"OK\n").unwrap();
            event(&mut owner, "preload_start");
            assert_eq!(event(&mut owner, "preload_end")["confirmed"], 1);
            owner.get_mut().write_all(b"OK\n").unwrap();
            assert_eq!(owner.read_line(&mut String::new()).unwrap(), 0);
        });
        let sink = Receipts::register(worker, [1, 2, 3], json!({"event": "identity"})).unwrap();
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("stop");
        let receipts = PhaseReceipts {
            sink: &sink,
            phase: "inflight_1",
            clients: &[],
            stop_file: &marker,
        };
        let error = preload_owner(
            [(0, 0), (1, 0)].into(),
            dir.path(),
            "test-plan",
            &AtomicBool::new(false),
            Some(&receipts),
            |partition, _| {
                let marker = &marker;
                async move {
                    assert_eq!(partition, 0);
                    std::fs::write(marker, "stop").unwrap();
                    Ok(())
                }
            },
        )
        .await
        .unwrap_err();
        assert_eq!(error, "v3_stop_marker");
        let saved: Value =
            serde_json::from_slice(&std::fs::read(dir.path().join("preload.json")).unwrap())
                .unwrap();
        assert_eq!(saved["attempted"], 1);
        assert_eq!(saved["confirmed"], json!([0]));
        drop(sink);
        receiver.join().unwrap();
    }
}
