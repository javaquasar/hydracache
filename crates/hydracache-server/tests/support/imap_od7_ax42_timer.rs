use std::sync::mpsc as control;
use std::thread::{self, JoinHandle};
use std::time::Duration;

use rustix::time::{clock_gettime, ClockId, Timespec};
use serde::Serialize;
use tokio::{sync::mpsc, time::Instant};

use super::measurement::{ns, paced_offset};

const TICKET_CAPACITY: usize = 8;
const NS_PER_SEC: u64 = 1_000_000_000;

pub(super) fn monotonic_ns() -> u64 {
    let time = clock_gettime(ClockId::Monotonic);
    time.tv_sec as u64 * NS_PER_SEC + time.tv_nsec as u64
}

fn sleep_absolute(target: u64) -> rustix::io::Result<()> {
    let time = Timespec {
        tv_sec: (target / NS_PER_SEC) as _,
        tv_nsec: (target % NS_PER_SEC) as _,
    };
    loop {
        match rustix::thread::clock_nanosleep_absolute(ClockId::Monotonic, &time) {
            Err(rustix::io::Errno::INTR) => continue,
            result => return result,
        }
    }
}

#[derive(Clone, Copy, Serialize)]
pub(super) struct Clock {
    #[serde(skip)]
    pub start: Instant,
    pub start_mono_ns: u64,
    pub bridge_before_ns: u64,
    pub bridge_after_ns: u64,
    pub start_lead_ns: u64,
}

impl Clock {
    pub(super) fn capture(lead: Duration) -> Self {
        let before = monotonic_ns();
        let start = Instant::now() + lead;
        let after = monotonic_ns();
        Self {
            start,
            start_mono_ns: before + (after - before) / 2 + ns(lead),
            bridge_before_ns: before,
            bridge_after_ns: after,
            start_lead_ns: ns(lead),
        }
    }
}

#[derive(Debug, Serialize)]
pub(super) struct Ticket {
    #[serde(skip)]
    pub id: u64,
    pub deadline_mono_ns: u64,
    pub decision_mono_ns: u64,
    pub wake_mono_ns: Option<u64>,
    pub producer_release_mono_ns: u64,
}

impl Ticket {
    pub(super) fn relative(clock: Clock, time: u64) -> u64 {
        time.saturating_sub(clock.start_mono_ns)
    }
}

#[derive(Serialize)]
pub(super) struct TimerReport {
    pub ticket_capacity: usize,
    pub producer_terminal: &'static str,
    pub error: Option<i32>,
    pub thread: Option<TimerThread>,
}

#[derive(Serialize)]
pub(super) struct TimerThread {
    tid: i32,
    affinity: Vec<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    affinity_after: Option<Vec<usize>>,
    entered_mono_ns: u64,
    stopped_mono_ns: u64,
    status_before: Option<(u64, u64)>,
    status_after: Option<(u64, u64)>,
}

fn switches() -> Option<(u64, u64)> {
    let status = std::fs::read_to_string("/proc/thread-self/status").ok()?;
    let read = |key| {
        status
            .lines()
            .find_map(|line| line.strip_prefix(key))?
            .trim()
            .parse()
            .ok()
    };
    Some((
        read("voluntary_ctxt_switches:")?,
        read("nonvoluntary_ctxt_switches:")?,
    ))
}

type WorkerResult = Result<(bool, TimerThread), i32>;
type Start = (Clock, usize, f64);

pub(super) struct AbsolutePacer {
    receiver: Option<mpsc::Receiver<Ticket>>,
    worker: Option<JoinHandle<WorkerResult>>,
    begin: Option<control::Sender<Start>>,
    hold: Option<control::Sender<()>>,
}

impl AbsolutePacer {
    pub(super) fn start_on(
        clock: Clock,
        count: usize,
        rate: f64,
        cpu: Option<usize>,
    ) -> std::io::Result<Self> {
        Self::spawn(cpu, move |_| Some((clock, count, rate)), None)
    }

    pub(super) fn prepare_on(cpu: usize) -> Result<(Self, u32), String> {
        let (ready, identity) = control::sync_channel(0);
        let (begin, start) = control::channel();
        let (hold, exit) = control::channel();
        let mut pacer = Self::spawn(
            Some(cpu),
            move |tid| {
                ready.send(tid as u32).ok()?;
                start.recv().ok()
            },
            Some(exit),
        )
        .map_err(|error| error.to_string())?;
        pacer.begin = Some(begin);
        pacer.hold = Some(hold);
        match identity.recv() {
            Ok(tid) => Ok((pacer, tid)),
            Err(_) => {
                let report = pacer.finish();
                Err(format!(
                    "absolute pacer setup failed: {}",
                    report.error.map_or_else(
                        || report.producer_terminal.to_owned(),
                        |error| error.to_string()
                    )
                ))
            }
        }
    }

    pub(super) fn begin(&mut self, clock: Clock, count: usize, rate: f64) -> Result<(), String> {
        self.begin
            .take()
            .ok_or("absolute pacer is not prepared")?
            .send((clock, count, rate))
            .map_err(|_| "prepared absolute pacer disappeared before start".into())
    }

    fn spawn(
        cpu: Option<usize>,
        prepare: impl FnOnce(i32) -> Option<Start> + Send + 'static,
        exit: Option<control::Receiver<()>>,
    ) -> std::io::Result<Self> {
        let (sender, receiver) = mpsc::channel(TICKET_CAPACITY);
        let worker = thread::Builder::new()
            .name("od7-absolute-pacer".into())
            .spawn(move || {
                use rustix::thread::{gettid, sched_getaffinity, sched_setaffinity, CpuSet};
                if let Some(cpu) = cpu {
                    let mut set = CpuSet::new();
                    set.set(cpu);
                    sched_setaffinity(None, &set).map_err(|error| error.raw_os_error())?;
                }
                let mask = sched_getaffinity(None).map_err(|error| error.raw_os_error())?;
                let affinity = (0..CpuSet::MAX_CPU)
                    .filter(|&cpu| mask.is_set(cpu))
                    .collect::<Vec<_>>();
                if cpu.is_some_and(|cpu| affinity != [cpu]) {
                    return Err(rustix::io::Errno::INVAL.raw_os_error());
                }
                let mut proof = TimerThread {
                    tid: gettid().as_raw_nonzero().get(),
                    affinity,
                    affinity_after: None,
                    entered_mono_ns: monotonic_ns(),
                    stopped_mono_ns: 0,
                    status_before: switches(),
                    status_after: None,
                };
                let Some((clock, count, rate)) = prepare(proof.tid) else {
                    return Ok((false, proof));
                };
                let mut complete = true;
                for id in 0..count as u64 {
                    let deadline_mono_ns = clock.start_mono_ns + ns(paced_offset(rate, id));
                    let decision_mono_ns = monotonic_ns();
                    let wake_mono_ns = if decision_mono_ns < deadline_mono_ns {
                        sleep_absolute(deadline_mono_ns).map_err(|error| error.raw_os_error())?;
                        Some(monotonic_ns())
                    } else {
                        None
                    };
                    let ticket = Ticket {
                        id,
                        deadline_mono_ns,
                        decision_mono_ns,
                        wake_mono_ns,
                        producer_release_mono_ns: monotonic_ns(),
                    };
                    if sender.blocking_send(ticket).is_err() {
                        complete = false;
                        break;
                    }
                }
                proof.stopped_mono_ns = monotonic_ns();
                proof.status_after = switches();
                if cpu.is_some() {
                    let mask = sched_getaffinity(None).map_err(|error| error.raw_os_error())?;
                    let after: Vec<_> = (0..CpuSet::MAX_CPU)
                        .filter(|&cpu| mask.is_set(cpu))
                        .collect();
                    if after != proof.affinity {
                        complete = false;
                    }
                    proof.affinity_after = Some(after);
                }
                // Close ticket production but keep the pinned task available at the drain boundary.
                drop(sender);
                if let Some(exit) = exit {
                    let _ = exit.recv();
                }
                Ok((complete, proof))
            })?;
        Ok(Self {
            receiver: Some(receiver),
            worker: Some(worker),
            begin: None,
            hold: None,
        })
    }

    pub(super) async fn receive(&mut self) -> Option<Ticket> {
        self.receiver.as_mut().unwrap().recv().await
    }

    pub(super) fn finish(mut self) -> TimerReport {
        self.receiver.take();
        self.begin.take();
        self.hold.take();
        let (producer_terminal, error, thread) = match self.worker.take().unwrap().join() {
            Ok(Ok((true, proof))) => ("completed", None, Some(proof)),
            Ok(Ok((false, proof))) => ("receiver_closed", None, Some(proof)),
            Ok(Err(code)) => ("error", Some(code), None),
            Err(_) => ("panic", None, None),
        };
        TimerReport {
            ticket_capacity: TICKET_CAPACITY,
            producer_terminal,
            error,
            thread,
        }
    }
}

impl Drop for AbsolutePacer {
    fn drop(&mut self) {
        self.receiver.take();
        self.begin.take();
        self.hold.take();
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn prepared_pacer_keeps_its_tid_alive_through_drain() {
        use rustix::thread::{sched_getaffinity, CpuSet};
        let affinity = sched_getaffinity(None).unwrap();
        let cpu = (0..CpuSet::MAX_CPU)
            .find(|&cpu| affinity.is_set(cpu))
            .unwrap();
        let (mut pacer, tid) = AbsolutePacer::prepare_on(cpu).unwrap();
        let task = format!("/proc/self/task/{tid}/stat");
        assert!(std::fs::read_to_string(&task).is_ok());
        let clock = Clock::capture(Duration::from_millis(5));
        pacer.begin(clock, 2, 1_000.0).unwrap();
        assert_eq!(pacer.receive().await.unwrap().id, 0);
        assert_eq!(pacer.receive().await.unwrap().id, 1);
        assert!(pacer.receive().await.is_none());
        assert!(std::fs::read_to_string(&task).is_ok());
        let report = pacer.finish();
        assert_eq!(report.producer_terminal, "completed");
        let proof = report.thread.unwrap();
        assert_eq!(proof.tid as u32, tid);
        assert_eq!(proof.affinity_after, Some(vec![cpu]));
        // A pre-flight CPU coverage failure drops the armed object before begin.
        drop(AbsolutePacer::prepare_on(cpu).unwrap());
    }

    #[tokio::test]
    async fn absolute_pacer_keeps_the_duration_grid_and_joins_on_stop() {
        let rate = 1_745.185_762_579_507;
        let clock = Clock::capture(Duration::from_millis(5));
        let mut pacer = AbsolutePacer::start_on(clock, 12_288, rate, None).unwrap();
        for id in 0..12 {
            let ticket = pacer.receive().await.unwrap();
            assert_eq!(ticket.id, id);
            assert_eq!(
                ticket.deadline_mono_ns,
                clock.start_mono_ns + ns(paced_offset(rate, id))
            );
            assert!(ticket.producer_release_mono_ns >= ticket.deadline_mono_ns);
            match ticket.wake_mono_ns {
                Some(wake) => {
                    assert!(ticket.decision_mono_ns < ticket.deadline_mono_ns);
                    assert!(
                        wake >= ticket.deadline_mono_ns && wake <= ticket.producer_release_mono_ns
                    );
                }
                None => assert!(ticket.decision_mono_ns >= ticket.deadline_mono_ns),
            }
        }
        let terminal = pacer.finish();
        assert_eq!(terminal.ticket_capacity, 8);
        assert_eq!(terminal.producer_terminal, "receiver_closed");
    }
}
